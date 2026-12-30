import logging

from bi_etl.config.notifiers_config import LogNotifierConfig
from bi_etl.notifiers import LogNotifier

LOGGER_NAME = 'bi_etl.notifiers.log_notifier.LogNotifier'


class TestLogNotifier:
    def test_logs_subject_and_message(self, caplog):
        notifier = LogNotifier()

        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            notifier.send('The subject', 'The message')

        assert [r.getMessage() for r in caplog.records if r.name == LOGGER_NAME] == ['The subject', 'The message']
        assert all(r.levelno == logging.INFO for r in caplog.records)

    def test_default_config_includes_sensitive_message(self, caplog):
        notifier = LogNotifier()

        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            notifier.send('subject', 'message', sensitive_message='the secret')

        assert 'the secret' in caplog.text

    def test_sensitive_message_can_be_excluded_by_config(self, caplog):
        notifier = LogNotifier(LogNotifierConfig(include_sensitive=False))

        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            notifier.send('subject', 'message', sensitive_message='the secret')

        assert 'the secret' not in caplog.text
        assert 'message' in caplog.text

    def test_none_values_are_skipped(self, caplog):
        notifier = LogNotifier()

        with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
            notifier.send(None, 'only message')
            notifier.send('only subject', None)

        assert [r.getMessage() for r in caplog.records if r.name == LOGGER_NAME] == ['only message', 'only subject']

    def test_extra_arguments_are_warned_about(self, caplog):
        notifier = LogNotifier()

        with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
            notifier.send('subject', 'message', labels=['x'])

        assert 'Extra arguments not used by this notifier (1)' in caplog.text

    def test_name_and_config(self):
        config = LogNotifierConfig()

        notifier = LogNotifier(config, name='log channel')

        assert notifier.name == 'log channel'
        assert notifier.config_section is config
        assert LogNotifier().config_section.include_sensitive is True

    def test_post_status_is_not_supported(self):
        import pytest
        with pytest.raises(NotImplementedError):
            LogNotifier().post_status('status')