import email
import io
import logging
import smtplib
from email.message import EmailMessage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from types import SimpleNamespace
from unittest import mock

import pytest

from bi_etl.config.notifiers_config import SMTP_Notifier
from bi_etl.notifiers import Email
from bi_etl.notifiers.notifier_base import NotifierAttachment, NotifierException


def _config(**kwargs) -> SMTP_Notifier:
    values = dict(
        email_from='from@example.com',
        gateway_host='smtp.example.net',
        gateway_port=25,
        distro_list=['a@example.com', 'b@example.com'],
        user_id='smtp_user',
        password_source='CONFIG_FILE',
        raw_password='the_password',
        validate_password_on_load=False,
    )
    values.update(kwargs)
    return SMTP_Notifier(**values)


@pytest.fixture
def smtp():
    """Replace the smtplib connection classes (but not its exception classes)."""
    with mock.patch('smtplib.SMTP') as smtp_class, mock.patch('smtplib.SMTP_SSL') as ssl_class:
        smtp_class.return_value.send_message.return_value = {}
        ssl_class.return_value.send_message.return_value = {}
        yield SimpleNamespace(
            plain_class=smtp_class,
            ssl_class=ssl_class,
            server=smtp_class.return_value,
            ssl_server=ssl_class.return_value,
        )


def _sent_message(server) -> MIMEText:
    return server.send_message.call_args.args[0]


def _sent_text(server) -> str:
    return _sent_message(server).get_payload(decode=True).decode('utf-8')


class TestEmailSend:
    def test_sends_text_message(self, smtp):
        notifier = Email(_config())

        notifier.send('The subject', 'The message')

        smtp.plain_class.assert_called_once_with('smtp.example.net', port=25)
        smtp.ssl_class.assert_not_called()
        smtp.server.login.assert_called_once_with('smtp_user', 'the_password')
        smtp.server.send_message.assert_called_once()
        sent = _sent_message(smtp.server)
        assert sent['subject'] == 'The subject'
        assert sent['Sender'] == 'from@example.com'
        assert sent['To'] == 'a@example.com,b@example.com'
        assert _sent_text(smtp.server) == 'The message'
        smtp.server.quit.assert_called_once()

    def test_use_ssl(self, smtp):
        Email(_config(use_ssl=True, gateway_port=465)).send('subject', 'message')

        smtp.ssl_class.assert_called_once_with('smtp.example.net', port=465)
        smtp.plain_class.assert_not_called()
        smtp.ssl_server.send_message.assert_called_once()
        smtp.ssl_server.quit.assert_called_once()

    def test_missing_gateway_host_is_blank(self, smtp):
        Email(_config(gateway_host=None)).send('subject', 'message')

        smtp.plain_class.assert_called_once_with('', port=25)

    @pytest.mark.parametrize('debug', [True, False])
    def test_debug_level(self, smtp, debug):
        Email(_config(debug=debug)).send('subject', 'message')

        smtp.server.set_debuglevel.assert_called_once_with(debug)

    def test_extra_arguments_are_warned_about(self, smtp, caplog):
        with caplog.at_level(logging.WARNING):
            Email(_config()).send('subject', 'message', labels=['x'])

        assert 'Extra arguments not used by this notifier (1)' in caplog.text

    def test_none_message(self, smtp):
        Email(_config()).send('subject', None)

        assert _sent_text(smtp.server) == 'No description'

    def test_none_subject_leaves_subject_header_out(self, smtp):
        Email(_config()).send(None, 'message')

        assert 'subject' not in _sent_message(smtp.server)

    def test_line_breaks_in_subject_are_removed(self, smtp):
        Email(_config()).send('line one\nline two\rline three', 'message')

        assert _sent_message(smtp.server)['subject'] == 'line one line two line three'

    def test_sensitive_message_is_left_out_by_default(self, smtp):
        Email(_config()).send('subject', 'message', sensitive_message='the secret')

        assert _sent_text(smtp.server) == 'message'

    def test_sensitive_message_is_included_if_configured(self, smtp):
        Email(_config(include_sensitive=True)).send('subject', 'message', sensitive_message='the secret')

        assert _sent_text(smtp.server) == 'message\nthe secret'


class TestEmailRecipients:
    def test_distro_list_text_is_split(self, smtp):
        config = _config()
        config.__dict__['distro_list'] = 'a@example.com; b@example.com\n c@example.com'

        Email(config).send('subject', 'message')

        assert _sent_message(smtp.server)['To'] == 'a@example.com,b@example.com,c@example.com'

    def test_empty_distro_list_is_warned_about(self, smtp, caplog):
        with caplog.at_level(logging.WARNING):
            Email(_config(distro_list=[])).send('subject', 'message')

        assert 'distro_list option not found' in caplog.text

    def test_distro_list_of_wrong_type_is_an_error(self, smtp):
        config = _config()
        config.__dict__['distro_list'] = 42

        with pytest.raises(ValueError, match='distro_list not list or string'):
            Email(config).send('subject', 'message')

        smtp.plain_class.assert_not_called()


class TestEmailMessageObject:
    def test_message_object_gets_subject_to_and_sender(self, smtp):
        message = EmailMessage()
        message.set_content('body')

        Email(_config()).send('The subject', message)

        sent = _sent_message(smtp.server)
        assert sent is message
        assert sent['subject'] == 'The subject'
        # EmailMessage reformats address lists, so compare the addresses
        assert [address.strip() for address in sent['To'].split(',')] == ['a@example.com', 'b@example.com']
        assert sent['Sender'] == 'from@example.com'

    def test_message_object_headers_are_kept(self, smtp):
        message = EmailMessage()
        message['To'] = 'someone@example.com'
        message['From'] = 'me@example.com'
        message.set_content('body')

        Email(_config()).send(None, message)

        sent = _sent_message(smtp.server)
        assert sent['To'] == 'someone@example.com'
        assert sent['From'] == 'me@example.com'
        assert 'Sender' not in sent
        assert 'subject' not in sent


def _attachment_parts(sent) -> list:
    """The parts of the sent message that are attachments."""
    return [part for part in sent.walk() if part.get_content_disposition() == 'attachment']


class TestEmailAttachment:
    def test_attachment_is_added_to_a_text_message(self, smtp):
        attachment = NotifierAttachment(b'file data', filename='report.txt')

        Email(_config()).send('The subject', 'The message', attachment=attachment)

        sent = _sent_message(smtp.server)
        assert sent.get_content_type() == 'multipart/mixed'
        text_part, attachment_part = sent.get_payload()
        assert text_part.get_content_type() == 'text/plain'
        assert text_part.get_payload(decode=True) == b'The message'
        assert attachment_part.get_filename() == 'report.txt'
        assert attachment_part.get_content_disposition() == 'attachment'
        assert attachment_part.get_payload(decode=True) == b'file data'

    def test_addressing_headers_are_on_the_multipart_message_and_not_the_text_part(self, smtp):
        attachment = NotifierAttachment(b'file data', filename='report.txt')

        Email(_config()).send('The subject', 'The message', attachment=attachment)

        sent = _sent_message(smtp.server)
        assert sent['subject'] == 'The subject'
        assert sent['Sender'] == 'from@example.com'
        assert sent['To'] == 'a@example.com,b@example.com'
        text_part = sent.get_payload()[0]
        for header in ('subject', 'Sender', 'To'):
            assert header not in text_part

    def test_sent_message_is_valid_mime_when_parsed_again(self, smtp):
        attachment = NotifierAttachment(b'\x00\x01 binary \xff data', filename='data.bin')

        Email(_config()).send('subject', 'message', attachment=attachment)

        parsed = email.message_from_bytes(_sent_message(smtp.server).as_bytes())
        assert parsed.get_content_type() == 'multipart/mixed'
        [attachment_part] = _attachment_parts(parsed)
        assert attachment_part.get_filename() == 'data.bin'
        assert attachment_part.get_payload(decode=True) == b'\x00\x01 binary \xff data'

    def test_attachment_from_a_large_file_kept_in_a_temporary_file(self, smtp):
        content = b'0123456789' * 100
        attachment = NotifierAttachment(io.BytesIO(content), filename='big.txt', spill_to_disk_bytes=10)

        Email(_config()).send('subject', 'message', attachment=attachment)

        [attachment_part] = _attachment_parts(_sent_message(smtp.server))
        assert attachment_part.get_payload(decode=True) == content

    def test_no_attachment_leaves_a_plain_text_message(self, smtp):
        Email(_config()).send('subject', 'message')

        sent = _sent_message(smtp.server)
        assert not sent.is_multipart()
        assert sent.get_content_type() == 'text/plain'

    def test_text_message_object_is_wrapped_and_keeps_its_headers(self, smtp):
        message = MIMEText('body text')
        message['To'] = 'someone@example.com'
        message['From'] = 'me@example.com'
        attachment = NotifierAttachment(b'file data', filename='report.txt')

        Email(_config()).send('The subject', message, attachment=attachment)

        sent = _sent_message(smtp.server)
        assert sent.get_content_type() == 'multipart/mixed'
        assert sent['To'] == 'someone@example.com'
        assert sent['From'] == 'me@example.com'
        assert sent['subject'] == 'The subject'
        text_part, attachment_part = sent.get_payload()
        assert text_part.get_payload(decode=True) == b'body text'
        assert 'To' not in text_part and 'From' not in text_part
        assert attachment_part.get_filename() == 'report.txt'

    def test_alternative_message_object_gets_the_attachment_beside_the_alternatives(self, smtp):
        message = EmailMessage()
        message.set_content('body')
        message.add_alternative('<p>body</p>', subtype='html')
        attachment = NotifierAttachment(b'file data', filename='report.txt')

        Email(_config()).send('subject', message, attachment=attachment)

        sent = _sent_message(smtp.server)
        assert sent.get_content_type() == 'multipart/mixed'
        alternatives, attachment_part = sent.get_payload()
        assert alternatives.get_content_type() == 'multipart/alternative'
        assert [part.get_content_type() for part in alternatives.get_payload()] == ['text/plain', 'text/html']
        assert attachment_part.get_filename() == 'report.txt'
        assert attachment_part.get_payload(decode=True) == b'file data'

    def test_mixed_message_object_gets_the_attachment_added_to_it(self, smtp):
        message = MIMEMultipart('mixed')
        message.attach(MIMEText('body text'))
        attachment = NotifierAttachment(b'file data', filename='report.txt')

        Email(_config()).send('subject', message, attachment=attachment)

        sent = _sent_message(smtp.server)
        assert sent is message
        assert [part.get_content_type() for part in sent.get_payload()] == ['text/plain', 'application/octet-stream']

    def test_callers_message_object_keeps_its_headers(self, smtp):
        message = MIMEText('body text')
        message['To'] = 'someone@example.com'
        attachment = NotifierAttachment(b'file data', filename='report.txt')

        Email(_config()).send('subject', message, attachment=attachment)

        # Email.send adds the subject and sender to the message it is given, but the wrapping does not remove them
        assert message['To'] == 'someone@example.com'
        assert message['subject'] == 'subject'
        assert not message.is_multipart()


class TestEmailErrors:
    @pytest.mark.parametrize(
        'error',
        [
            smtplib.SMTPRecipientsRefused({'a@example.com': (550, b'no such user')}),
            smtplib.SMTPHeloError(500, b'bad helo'),
            smtplib.SMTPSenderRefused(550, b'sender refused', 'from@example.com'),
            smtplib.SMTPDataError(554, b'bad data'),
        ],
        ids=lambda error: type(error).__name__,
    )
    def test_smtp_errors_are_logged_and_not_raised_by_default(self, smtp, caplog, error):
        smtp.server.send_message.side_effect = error

        with caplog.at_level(logging.CRITICAL):
            Email(_config()).send('subject', 'message')

        assert any(record.levelno == logging.CRITICAL for record in caplog.records)
        smtp.server.quit.assert_called_once()

    @pytest.mark.parametrize(
        'error',
        [
            smtplib.SMTPRecipientsRefused({'a@example.com': (550, b'no such user')}),
            smtplib.SMTPHeloError(500, b'bad helo'),
            smtplib.SMTPSenderRefused(550, b'sender refused', 'from@example.com'),
            smtplib.SMTPDataError(554, b'bad data'),
        ],
        ids=lambda error: type(error).__name__,
    )
    def test_smtp_errors_are_raised_as_notifier_exception_if_requested(self, smtp, error):
        smtp.server.send_message.side_effect = error

        with pytest.raises(NotifierException):
            Email(_config()).send('subject', 'message', throw_exception=True)

        smtp.server.quit.assert_called_once()

    def test_refused_recipients_are_warned_about(self, smtp, caplog):
        smtp.server.send_message.return_value = {'b@example.com': (550, b'mailbox full')}

        with caplog.at_level(logging.WARNING):
            Email(_config()).send('subject', 'message')

        assert 'Problem sending to: b@example.com' in caplog.text

    def test_other_errors_are_raised_and_not_quit(self, smtp):
        smtp.plain_class.side_effect = ConnectionRefusedError('no server')

        with pytest.raises(ConnectionRefusedError):
            Email(_config()).send('subject', 'message')

        smtp.server.quit.assert_not_called()

    def test_error_while_quitting_is_logged_not_raised(self, smtp, caplog):
        smtp.server.quit.side_effect = smtplib.SMTPServerDisconnected('gone')

        with caplog.at_level(logging.ERROR):
            Email(_config()).send('subject', 'message')

        smtp.server.send_message.assert_called_once()
        assert 'gone' in caplog.text


def test_name_and_config():
    config = _config()

    notifier = Email(config, name='email channel')

    assert notifier.name == 'email channel'
    assert notifier.config_section is config