import logging
import sys
import time
import types
import unittest
from unittest import mock, SkipTest

import pytest

from bi_etl.config.notifiers_config import SlackNotifier
from bi_etl.notifiers import Slack
from tests.config_for_tests import EnvironmentSpecificConfigForTests


class TestSlackMock(unittest.TestCase):
    def test_send_config_token(self):
        notifier_config = SlackNotifier(
            channel='test',
            token='secret_token'
        )
        try:
            with mock.patch('slack_sdk.WebClient') as client_class:
                notifier = Slack(notifier_config)
                client_class.assert_called_with('secret_token')
                client = client_class.return_value
                notifier.send('Subject', 'test_send')
                client.chat_postMessage.assert_called_with(
                    channel='test',
                    text='Subject: test_send',
                    link_names=False
                )
        except ModuleNotFoundError as e:
            raise SkipTest(f"Slack mock failed {e}")

    # TODO: Mock response['error'] == 'ratelimited'
    # TODO: Mock post_status scenarios
    # TODO: Test with keepass / keyring. Do we mock those?


class BaseTestLiveSlack(unittest.TestCase):
    def setUp(self, slack_config=None):
        raise unittest.SkipTest(f"Skip BaseTestLiveSlack")

    def _setUp(self, slack_config_name: str):
        # Note use tox.ini to test using different slack libraries
        self.slack_config = None
        self.env_config = None
        try:
            self.env_config = EnvironmentSpecificConfigForTests()
            # Inherited classes should set slack_config
            self.slack_config = getattr(self.env_config, slack_config_name)
            if self.slack_config is None:
                raise unittest.SkipTest(f"Skip {self} due to no {slack_config_name} section")
            else:
                self.notifier = Slack(self.slack_config)
        except ValueError as e:
            raise unittest.SkipTest(f"Skip {self} due to config error {e}")
        except FileNotFoundError as e:
            raise unittest.SkipTest(f"Skip {self} due to not finding config {e}")
        except ImportError as e:
            raise unittest.SkipTest(f"Skip {self} due to not finding required module {e}")

    def test_send(self):
        self.notifier.send('Subject', 'test_send')

    def test_status(self):
        for i in range(1, 3):
            self.notifier.post_status(f'test_status {i}')
            time.sleep(0.1)
        self.notifier.send('Send', 'interrupts status')
        for i in range(3, 5):
            self.notifier.post_status(f'test_status {i}')
            time.sleep(0.1)


class TestSlackDirect(BaseTestLiveSlack):
    def setUp(self, slack_config=None):
        # Use the config in section Slack_Test_direct of tests/test_config.ini
        self._setUp('Slack_Test_direct')


class TestSlackKeyring(BaseTestLiveSlack):
    def setUp(self, slack_config=None):
        # Use the config in section Slack_Test_Keyring of tests/test_config.ini
        self._setUp('Slack_Test_Keyring')


class TestSlackKeePass(BaseTestLiveSlack):
    def setUp(self, slack_config=None):
        # Use the config in section Slack_Test_Keepass of tests/test_config.ini
        self._setUp('Slack_Test_Keepass')


def _slack_error(error: str):
    from slack_sdk.errors import SlackApiError
    return SlackApiError(message=error, response={'error': error})


@pytest.fixture
def web_client_class():
    pytest.importorskip('slack_sdk')
    with mock.patch('slack_sdk.WebClient') as client_class:
        yield client_class


def _slack(**config_kwargs) -> Slack:
    """Retries are off so that these tests only exercise the Slack specific code."""
    config_kwargs.setdefault('channel', 'test')
    config_kwargs.setdefault('token', 'secret_token')
    config_kwargs.setdefault('retry_enabled', False)
    return Slack(SlackNotifier(**config_kwargs))


class TestSlackInit:
    def test_token_from_credentials_when_not_in_config(self, web_client_class):
        with mock.patch('bi_etl.notifiers.slack.Credentials') as credentials_class:
            credentials_class.return_value.get_password.return_value = 'token_from_credentials'

            Slack(SlackNotifier(channel='test', retry_enabled=False))

        assert credentials_class.call_args.kwargs['user_id'] == 'slack'
        web_client_class.assert_called_once_with('token_from_credentials')

    def test_blank_token_also_uses_credentials(self, web_client_class):
        with mock.patch('bi_etl.notifiers.slack.Credentials') as credentials_class:
            credentials_class.return_value.get_password.return_value = 'token_from_credentials'

            Slack(SlackNotifier(channel='test', token='', retry_enabled=False))

        web_client_class.assert_called_once_with('token_from_credentials')

    def test_channel_and_mention_from_config(self, web_client_class):
        notifier = _slack(channel='alerts', mention='@here')

        assert notifier.slack_channel == 'alerts'
        assert notifier.mention == '@here'

    def test_unset_channel_disables_sending(self, web_client_class, caplog):
        with caplog.at_level(logging.INFO):
            notifier = _slack(channel='OVERRIDE_THIS_SETTING')
            notifier.send('Subject', 'message')

        assert notifier.slack_channel is None
        assert 'Slack channel not set' in caplog.text
        assert 'Slack message not sent: message' in caplog.text
        web_client_class.return_value.chat_postMessage.assert_not_called()

    def test_retry_setting_comes_from_config(self, web_client_class):
        assert Slack(SlackNotifier(channel='test', token='t')).retry_enabled is True
        assert Slack(SlackNotifier(channel='test', token='t', retry_enabled=False)).retry_enabled is False


class TestSlackSend:
    @pytest.mark.parametrize(
        'subject, message, expected',
        [
            ('Subject', 'Message', 'Subject: Message'),
            ('Subject', '', 'Subject'),
            ('Subject', None, 'Subject'),
            ('', 'Message', 'Message'),
            (None, 'Message', 'Message'),
        ],
    )
    def test_message_text(self, web_client_class, subject, message, expected):
        notifier = _slack()

        notifier.send(subject, message)

        web_client_class.return_value.chat_postMessage.assert_called_once_with(
            channel='test',
            text=expected,
            link_names=False,
        )

    def test_mention_is_added_and_names_are_linked(self, web_client_class):
        notifier = _slack(mention='@here')

        notifier.send('Subject', 'Message')

        web_client_class.return_value.chat_postMessage.assert_called_once_with(
            channel='test',
            text='Subject: Message @here',
            link_names=True,
        )

    def test_sensitive_message_is_not_posted_by_default(self, web_client_class):
        notifier = _slack()

        notifier.send('Subject', 'Message', sensitive_message='the secret')

        assert web_client_class.return_value.chat_postMessage.call_count == 1

    def test_sensitive_message_is_a_second_post_if_configured(self, web_client_class):
        notifier = _slack(include_sensitive=True, mention='@here')

        notifier.send('Subject', 'Message', sensitive_message='the secret')

        calls = web_client_class.return_value.chat_postMessage.call_args_list
        assert [call.kwargs['text'] for call in calls] == ['Subject: Message @here', 'the secret']
        # The mention is only on the main message
        assert calls[1].kwargs['link_names'] is False

    def test_extra_arguments_are_warned_about(self, web_client_class, caplog):
        notifier = _slack()

        with caplog.at_level(logging.WARNING):
            notifier.send('Subject', 'Message', labels=['x'])

        assert 'Extra arguments not used by this notifier (1)' in caplog.text

    def test_send_starts_a_new_status_message(self, web_client_class):
        notifier = _slack()
        notifier._status_ts = '123.45'

        notifier.send('Subject', 'Message')

        assert notifier._status_ts is None


class TestSlackPostMessage:
    def test_rate_limit_waits_and_tries_again(self, web_client_class):
        client = web_client_class.return_value
        client.chat_postMessage.side_effect = [_slack_error('ratelimited'), mock.MagicMock(data={'ok': True})]
        notifier = _slack()

        with mock.patch('bi_etl.notifiers.slack.sleep') as sleep:
            result = notifier._post_message('text')

        sleep.assert_called_once_with(1.5)
        assert client.chat_postMessage.call_count == 2
        assert result == {'ok': True}

    def test_other_errors_are_raised(self, web_client_class):
        from slack_sdk.errors import SlackApiError
        client = web_client_class.return_value
        client.chat_postMessage.side_effect = _slack_error('channel_not_found')
        notifier = _slack()

        with pytest.raises(SlackApiError):
            notifier.send('Subject', 'Message')

        assert client.chat_postMessage.call_count == 1

    def test_result_data_is_returned(self, web_client_class):
        web_client_class.return_value.chat_postMessage.return_value = mock.MagicMock(data={'ts': '1', 'channel': 'C'})

        assert _slack()._post_message('text') == {'ts': '1', 'channel': 'C'}

    def test_result_data_of_none_is_logged(self, web_client_class, caplog):
        web_client_class.return_value.chat_postMessage.return_value = mock.MagicMock(data=None)

        with caplog.at_level(logging.ERROR):
            result = _slack()._post_message('text')

        assert result is None
        assert 'API result has result.data of None' in caplog.text

    def test_result_without_data_is_logged(self, web_client_class, caplog):
        web_client_class.return_value.chat_postMessage.return_value = object()

        with caplog.at_level(logging.ERROR):
            result = _slack()._post_message('text')

        assert result is None
        assert 'API result did not include data' in caplog.text


class TestSlackPostUpdate:
    def test_update_is_sent(self, web_client_class):
        notifier = _slack()

        notifier._post_update(channel='C1', ts='123.45', text='new text')

        web_client_class.return_value.chat_update.assert_called_once_with(
            channel='C1',
            ts='123.45',
            text='new text',
            link_names=False,
        )

    def test_rate_limited_update_is_skipped(self, web_client_class):
        web_client_class.return_value.chat_update.side_effect = _slack_error('ratelimited')

        _slack()._post_update(channel='C1', ts='123.45', text='new text')

        assert web_client_class.return_value.chat_update.call_count == 1

    def test_other_update_errors_are_raised(self, web_client_class):
        from slack_sdk.errors import SlackApiError
        web_client_class.return_value.chat_update.side_effect = _slack_error('message_not_found')

        with pytest.raises(SlackApiError):
            _slack()._post_update(channel='C1', ts='123.45', text='new text')


class TestSlackPostStatus:
    def test_first_status_is_posted_and_later_statuses_update_it(self, web_client_class):
        client = web_client_class.return_value
        client.chat_postMessage.return_value = mock.MagicMock(data={'ts': '123.45', 'channel': 'C1'})
        notifier = _slack()

        notifier.post_status('status 1')
        notifier.post_status('status 2')
        notifier.post_status('status 3')

        client.chat_postMessage.assert_called_once_with(channel='test', text='status 1', link_names=False)
        assert notifier._status_ts == '123.45'
        assert notifier._status_channel == 'C1'
        assert [call.kwargs['text'] for call in client.chat_update.call_args_list] == ['status 2', 'status 3']
        assert all(call.kwargs['ts'] == '123.45' for call in client.chat_update.call_args_list)
        # Updates need the channel id from the result and not the friendly channel name
        assert all(call.kwargs['channel'] == 'C1' for call in client.chat_update.call_args_list)

    def test_send_interrupts_the_status_message(self, web_client_class):
        client = web_client_class.return_value
        client.chat_postMessage.return_value = mock.MagicMock(data={'ts': '123.45', 'channel': 'C1'})
        notifier = _slack()

        notifier.post_status('status 1')
        notifier.send('Subject', 'Message')
        notifier.post_status('status 2')

        # Status 2 is a new post below the regular message, not an update of status 1
        assert [call.kwargs['text'] for call in client.chat_postMessage.call_args_list] == [
            'status 1', 'Subject: Message', 'status 2'
        ]
        client.chat_update.assert_not_called()

    def test_result_without_timestamp_is_not_remembered(self, web_client_class):
        client = web_client_class.return_value
        client.chat_postMessage.return_value = mock.MagicMock(data={'ok': True})
        notifier = _slack()

        notifier.post_status('status 1')
        notifier.post_status('status 2')

        assert notifier._status_ts is None
        assert client.chat_postMessage.call_count == 2
        client.chat_update.assert_not_called()

    def test_no_channel(self, web_client_class, caplog):
        notifier = _slack(channel='OVERRIDE_THIS_SETTING')

        with caplog.at_level(logging.WARNING):
            assert notifier.post_status('status') is None

        assert "slack_channel = 'None'" in caplog.text
        web_client_class.return_value.chat_postMessage.assert_not_called()

    def test_slack_client_v1_is_not_supported(self, web_client_class):
        notifier = _slack()
        notifier._client_version = 1

        with pytest.warns(UserWarning, match='v1 not supported'):
            assert notifier.post_status('status') is None

        web_client_class.return_value.chat_postMessage.assert_not_called()


class TestSlackLibraryImport:
    def test_slack_sdk_is_used_when_available(self, web_client_class):
        notifier = _slack()

        assert notifier._client_version == 3

    def test_legacy_slack_library_is_used_if_slack_sdk_is_missing(self):
        legacy_slack = types.ModuleType('slack')
        legacy_slack.WebClient = mock.MagicMock()
        legacy_errors = types.ModuleType('slack.errors')
        legacy_errors.SlackApiError = type('LegacySlackApiError', (Exception,), {})

        with mock.patch.dict(
                sys.modules,
                {'slack_sdk': None, 'slack': legacy_slack, 'slack.errors': legacy_errors}
        ):
            notifier = _slack()

        assert notifier._client_version == 2
        legacy_slack.WebClient.assert_called_once_with('secret_token')
        assert notifier.SlackApiError is legacy_errors.SlackApiError

    def test_no_slack_library_is_an_error(self):
        with mock.patch.dict(sys.modules, {'slack_sdk': None, 'slack': None}):
            with pytest.raises(ImportError, match='slack-sdk or slackclient'):
                _slack()

