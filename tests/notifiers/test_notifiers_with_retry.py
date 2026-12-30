from unittest import mock

import pytest
from slack_sdk.errors import SlackApiError

from bi_etl.config.notifiers_config import JiraNotifier, SlackNotifier, RetryableNotifierConfig
from bi_etl.notifiers import Jira, Slack
from bi_etl.notifiers.notifier_retry import NotifierRetryMixin


def _slack_error() -> SlackApiError:
    return SlackApiError(message="failed", response={'error': 'internal_error'})


def _jira_config(**kwargs) -> JiraNotifier:
    return JiraNotifier(
        server='https://jira.example.net',
        project='TEST',
        user_id='jira_user',
        password_source='CONFIG_FILE',
        raw_password='secret',
        validate_password_on_load=False,
        **kwargs
    )


def test_config_retry_enabled_defaults_to_true():
    assert SlackNotifier(channel='test', token='secret_token').retry_enabled is True
    assert _jira_config().retry_enabled is True


def test_config_retry_enabled_can_be_turned_off():
    assert SlackNotifier(channel='test', token='secret_token', retry_enabled=False).retry_enabled is False
    assert _jira_config(retry_enabled=False).retry_enabled is False


def test_config_sections_use_the_retryable_base():
    assert issubclass(SlackNotifier, RetryableNotifierConfig)
    assert issubclass(JiraNotifier, RetryableNotifierConfig)


def test_notifiers_use_the_mixin():
    assert issubclass(Slack, NotifierRetryMixin)
    assert issubclass(Jira, NotifierRetryMixin)


class TestSlackRetry:
    def test_failed_post_is_retried_in_background(self):
        with mock.patch('slack_sdk.WebClient') as client_class:
            client = client_class.return_value
            client.chat_postMessage.side_effect = [_slack_error(), mock.MagicMock(data={'ok': True})]
            notifier = Slack(SlackNotifier(channel='test', token='secret_token'))
            notifier.retry_interval_seconds = 0.02

            notifier.send('Subject', 'test_send')  # Does not raise

            assert notifier.wait_for_retries(timeout=5)
            assert client.chat_postMessage.call_count == 2
            retried_text = client.chat_postMessage.call_args.kwargs['text']
            assert retried_text.startswith('Subject: RETRY! Original from: ')
            assert retried_text.endswith('\ntest_send')

    def test_retry_disabled_raises_like_before(self):
        with mock.patch('slack_sdk.WebClient') as client_class:
            client = client_class.return_value
            client.chat_postMessage.side_effect = _slack_error()
            notifier = Slack(SlackNotifier(channel='test', token='secret_token', retry_enabled=False))

            with pytest.raises(SlackApiError):
                notifier.send('Subject', 'test_send')

            assert notifier.pending_retry_count == 0
            assert client.chat_postMessage.call_count == 1

    def test_successful_post_is_unchanged(self):
        with mock.patch('slack_sdk.WebClient') as client_class:
            client = client_class.return_value
            notifier = Slack(SlackNotifier(channel='test', token='secret_token'))

            notifier.send('Subject', 'test_send')

            client.chat_postMessage.assert_called_once_with(
                channel='test',
                text='Subject: test_send',
                link_names=False,
            )
            assert notifier.pending_retry_count == 0


class TestJiraRetry:
    @staticmethod
    def _jira(**config_kwargs) -> Jira:
        with mock.patch('jira.client.JIRA'):
            return Jira(_jira_config(**config_kwargs))

    def test_failed_send_is_retried_with_the_same_jira_arguments(self):
        notifier = self._jira()
        notifier.retry_interval_seconds = 0.02
        with mock.patch.object(Jira, '_raw_send', side_effect=[ConnectionError('down'), None]) as raw_send:
            notifier.send(
                'Subject',
                'Message',
                labels=['label1'],
                priority='High',
                custom_fields={'Field': 1},
                subject_alternates=['Old subject'],
            )

            assert notifier.wait_for_retries(timeout=5)

        assert raw_send.call_count == 2
        for call in raw_send.call_args_list:
            assert call.kwargs['subject'] == 'Subject'
            assert call.kwargs['labels'] == ['label1']
            assert call.kwargs['priority'] == 'High'
            assert call.kwargs['custom_fields'] == {'Field': 1}
            assert call.kwargs['subject_alternates'] == ['Old subject']
        assert raw_send.call_args.kwargs['message'].startswith('RETRY! Original from: ')

    def test_retry_disabled_raises_like_before(self):
        notifier = self._jira(retry_enabled=False)
        with mock.patch.object(Jira, '_raw_send', side_effect=ConnectionError('down')) as raw_send:
            with pytest.raises(ConnectionError):
                notifier.send('Subject', 'Message')

        assert raw_send.call_count == 1
        assert notifier.pending_retry_count == 0

    def test_missing_subject_is_raised_and_not_retried(self):
        notifier = self._jira()
        with mock.patch.object(Jira, '_raw_send') as raw_send:
            with pytest.raises(ValueError, match='valid subject'):
                notifier.send(None, 'Message')

        raw_send.assert_not_called()
        assert notifier.pending_retry_count == 0