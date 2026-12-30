import gc
import io
import logging
import os
import pathlib
import tempfile

import pytest

from bi_etl.config import notifiers_config
from bi_etl.notifiers import NOTIFIER_CLASES, Email, Jira, LogNotifier, Slack
from bi_etl.notifiers.notifier_base import NotifierAttachment, NotifierBase, NotifierException, _remove_temp_file


class ReadReturnsInt:
    """A file like object whose read does not return str or bytes."""

    name = 'weird.bin'

    def read(self, size=-1):
        return 42


class TestNotifierAttachment:
    def test_bytes_content_needs_filename(self):
        with pytest.raises(ValueError, match='filename must be specified'):
            NotifierAttachment(b'data')

    def test_str_content_needs_filename(self):
        with pytest.raises(ValueError, match='filename must be specified'):
            NotifierAttachment('data')

    def test_file_without_name_needs_filename(self):
        with pytest.raises(ValueError, match='content.name or filename'):
            NotifierAttachment(io.BytesIO(b'data'))

    def test_file_name_is_used(self, tmp_path):
        path = tmp_path / 'report.txt'
        path.write_bytes(b'data')
        with path.open('rb') as f:
            attachment = NotifierAttachment(f)
            assert attachment.filename == str(path)

    def test_filename_overrides_file_name(self, tmp_path):
        path = tmp_path / 'report.txt'
        path.write_bytes(b'data')
        with path.open('rb') as f:
            attachment = NotifierAttachment(f, filename='other.txt')
            assert attachment.filename == 'other.txt'

    def test_filename_for_file_without_name(self):
        assert NotifierAttachment(io.BytesIO(b'data'), filename='f.bin').filename == 'f.bin'

    @pytest.mark.parametrize('content', [b'caf\xc3\xa9', 'café', io.BytesIO(b'caf\xc3\xa9'), io.StringIO('café')])
    def test_all_content_types_give_the_same_text_and_bytes(self, content):
        attachment = NotifierAttachment(content, filename='f.txt')

        assert attachment.str_content == 'café'
        assert attachment.bytes_content == b'caf\xc3\xa9'
        assert attachment.binary_reader.read() == b'caf\xc3\xa9'

    def test_file_content_can_be_read_more_than_once(self):
        attachment = NotifierAttachment(io.BytesIO(b'data'), filename='f.bin')

        assert attachment.bytes_content == b'data'
        assert attachment.bytes_content == b'data'
        assert attachment.str_content == 'data'
        assert attachment.binary_reader.read() == b'data'

    def test_binary_reader_can_be_used_more_than_once_for_a_file(self):
        attachment = NotifierAttachment(io.BytesIO(b'data'), filename='f.bin')

        assert attachment.binary_reader.read() == b'data'
        assert attachment.binary_reader.read() == b'data'

    def test_binary_reader_can_be_used_more_than_once_for_bytes(self):
        attachment = NotifierAttachment(b'data', filename='f.bin')

        assert attachment.binary_reader.read() == b'data'
        assert attachment.binary_reader.read() == b'data'

    def test_other_objects_are_converted_with_str(self):
        attachment = NotifierAttachment(12345, filename='number.txt')

        assert attachment.str_content == '12345'
        assert attachment.bytes_content == b'12345'
        assert attachment.binary_reader.read() == b'12345'

    def test_file_read_that_is_not_str_or_bytes_is_an_error_when_created(self):
        with pytest.raises(ValueError, match='not str or bytes'):
            NotifierAttachment(ReadReturnsInt())


LARGE_CONTENT = b'0123456789' * 100  # 1000 bytes


class TestNotifierAttachmentCopy:
    """The content is copied when the attachment is created, into a temporary file if it is large."""

    def test_content_is_copied_when_created(self):
        source = io.BytesIO(b'original')
        attachment = NotifierAttachment(source, filename='f.bin')

        source.seek(0)
        source.write(b'CHANGED!')
        source.close()

        assert attachment.bytes_content == b'original'
        assert attachment.binary_reader.read() == b'original'

    def test_copy_is_made_from_the_start_of_the_file(self):
        source = io.BytesIO(b'0123456789')
        source.seek(5)

        assert NotifierAttachment(source, filename='f.bin').bytes_content == b'0123456789'

    def test_closing_a_reader_does_not_affect_the_attachment_or_the_source(self):
        source = io.BytesIO(b'data')
        attachment = NotifierAttachment(source, filename='f.bin')

        reader = attachment.binary_reader
        reader.close()

        assert not source.closed
        assert attachment.binary_reader.read() == b'data'

    def test_content_up_to_the_threshold_stays_in_memory(self):
        attachment = NotifierAttachment(io.BytesIO(b'x' * 10), filename='f.bin', spill_to_disk_bytes=10)

        assert attachment._temp_path is None

    def test_large_content_is_kept_in_a_temporary_file(self):
        attachment = NotifierAttachment(io.BytesIO(LARGE_CONTENT), filename='f.bin', spill_to_disk_bytes=999)

        assert attachment._temp_path is not None
        assert attachment._data is None
        assert pathlib.Path(attachment._temp_path).read_bytes() == LARGE_CONTENT

    def test_threshold_can_be_set_on_the_class(self, monkeypatch):
        monkeypatch.setattr(NotifierAttachment, 'spill_to_disk_bytes', 5)

        attachment = NotifierAttachment(io.BytesIO(b'0123456789'), filename='f.bin')

        assert attachment._temp_path is not None

    def test_large_content_can_be_read_in_all_forms(self):
        source = io.BytesIO(LARGE_CONTENT)
        attachment = NotifierAttachment(source, filename='f.bin', spill_to_disk_bytes=10)
        source.close()

        assert attachment.bytes_content == LARGE_CONTENT
        assert attachment.str_content == LARGE_CONTENT.decode('utf-8')
        assert attachment.binary_reader.read() == LARGE_CONTENT

    def test_readers_of_a_temporary_file_are_independent(self):
        attachment = NotifierAttachment(io.BytesIO(LARGE_CONTENT), filename='f.bin', spill_to_disk_bytes=10)

        first = attachment.binary_reader
        second = attachment.binary_reader
        assert first.read(10) == LARGE_CONTENT[:10]

        assert second.read() == LARGE_CONTENT
        assert first.read() == LARGE_CONTENT[10:]
        first.close()
        assert not second.closed

    def test_large_text_is_stored_as_utf8_across_chunk_boundaries(self, monkeypatch):
        monkeypatch.setattr(NotifierAttachment, '_chunk_size', 7)
        text = 'café ☕ ' * 100

        attachment = NotifierAttachment(io.StringIO(text), filename='f.txt', spill_to_disk_bytes=100)

        assert attachment._temp_path is not None
        assert attachment.str_content == text
        assert attachment.bytes_content == text.encode('utf-8')

    def test_bytes_and_str_content_are_never_put_in_a_temporary_file(self):
        assert NotifierAttachment(LARGE_CONTENT, filename='f.bin', spill_to_disk_bytes=10)._temp_path is None
        assert NotifierAttachment('x' * 1000, filename='f.txt', spill_to_disk_bytes=10)._temp_path is None

    def test_temporary_file_is_removed_when_the_attachment_is_garbage_collected(self):
        attachment = NotifierAttachment(io.BytesIO(LARGE_CONTENT), filename='f.bin', spill_to_disk_bytes=10)
        path = attachment._temp_path
        assert os.path.exists(path)

        del attachment
        gc.collect()

        assert not os.path.exists(path)

    def test_temporary_file_is_kept_while_a_reader_is_open(self):
        attachment = NotifierAttachment(io.BytesIO(LARGE_CONTENT), filename='f.bin', spill_to_disk_bytes=10)
        path = attachment._temp_path
        reader = attachment.binary_reader

        del attachment
        gc.collect()
        assert os.path.exists(path)
        assert reader.read() == LARGE_CONTENT

        reader.close()
        del reader
        gc.collect()
        assert not os.path.exists(path)

    def test_removing_a_temporary_file_that_is_already_gone_is_not_an_error(self, tmp_path):
        _remove_temp_file(str(tmp_path / 'does_not_exist.tmp'))

    def test_temporary_file_that_cannot_be_removed_is_logged_not_raised(self, monkeypatch, caplog):
        def refuse(path):
            raise PermissionError('file is in use')

        monkeypatch.setattr(os, 'unlink', refuse)

        with caplog.at_level(logging.WARNING):
            _remove_temp_file('in_use.tmp')

        assert 'Could not remove temporary attachment file in_use.tmp' in caplog.text

    def test_failed_copy_does_not_leave_a_temporary_file(self, monkeypatch):
        created = []
        real_mkstemp = tempfile.mkstemp

        def spy_mkstemp(*args, **kwargs):
            fd, path = real_mkstemp(*args, **kwargs)
            created.append(path)
            return fd, path

        monkeypatch.setattr(tempfile, 'mkstemp', spy_mkstemp)

        class FailsPartWayThrough:
            name = 'f.bin'

            def __init__(self):
                self.reads = 0

            def read(self, size=-1):
                self.reads += 1
                if self.reads == 1:
                    return b'x' * 50
                raise OSError('disk read failed')

        with pytest.raises(OSError, match='disk read failed'):
            NotifierAttachment(FailsPartWayThrough(), spill_to_disk_bytes=10)

        assert len(created) == 1
        assert not os.path.exists(created[0])


class TestNotifierBase:
    def test_default_name_and_logger(self):
        notifier = NotifierBase()

        expected = f"{NotifierBase.__module__}.NotifierBase"
        assert notifier.name == expected
        assert notifier.log.name == expected

    def test_custom_name(self):
        notifier = NotifierBase(name='my notifier')

        assert notifier.name == 'my notifier'

    def test_default_config_section_names_the_class(self):
        class MyNotifier(NotifierBase):
            pass

        notifier = MyNotifier()

        assert isinstance(notifier.config_section, notifiers_config.NotifierConfigBase)
        assert notifier.config_section.notifier_class == f"{MyNotifier.__module__}.MyNotifier"
        assert 'MyNotifier' in str(notifier)

    def test_warn_kwargs_logs_each_extra_argument(self, caplog):
        notifier = NotifierBase()

        with caplog.at_level(logging.WARNING):
            notifier.warn_kwargs(color='red', size=3)

        assert 'Extra arguments not used by this notifier (2)' in caplog.text
        assert 'color = red' in caplog.text
        assert 'size = 3' in caplog.text

    def test_warn_kwargs_is_quiet_without_arguments(self, caplog):
        with caplog.at_level(logging.WARNING):
            NotifierBase().warn_kwargs()

        assert caplog.text == ''

    def test_send_does_nothing(self):
        assert NotifierBase().send('subject', 'message', sensitive_message='s', throw_exception=True) is None

    def test_post_status_is_not_implemented(self):
        with pytest.raises(NotImplementedError):
            NotifierBase().post_status('status')

    def test_notifier_exception_is_an_exception(self):
        assert issubclass(NotifierException, Exception)


def test_notifier_classes_map():
    assert NOTIFIER_CLASES == {
        'Email': Email,
        'LogNotifier': LogNotifier,
        'Slack': Slack,
        'Jira': Jira,
    }
    assert all(issubclass(notifier_class, NotifierBase) for notifier_class in NOTIFIER_CLASES.values())