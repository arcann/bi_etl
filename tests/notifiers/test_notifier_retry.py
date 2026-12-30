import io
import logging
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import pytest

from bi_etl.notifiers.notifier_base import NotifierAttachment, NotifierBase
from bi_etl.notifiers.notifier_retry import NotifierRetryMixin, _finish_retries_at_exit

PACKAGE_ROOT = Path(__file__).resolve().parent.parent.parent


class FlakyNotifier(NotifierRetryMixin, NotifierBase):
    """A notifier whose deliveries fail while ``fail`` is True (or for the first ``fail_times`` calls)."""

    def __init__(self, *, fail: bool = False, fail_times: int = 0, **kwargs):
        self.fail = fail
        self.fail_times = fail_times
        self.attempt_thread_names: list[str] = []
        self.delivered: list[dict] = []
        super().__init__(
            retry_interval_seconds=kwargs.pop('retry_interval_seconds', 0.02),
            **kwargs
        )

    def _raw_send(
            self,
            subject: str,
            message: str,
            sensitive_message: Optional[str] = None,
            attachment: Optional[NotifierAttachment] = None,
            **kwargs
    ):
        self.attempt_thread_names.append(threading.current_thread().name)
        if self.fail:
            raise ConnectionError("service down")
        if self.fail_times > 0:
            self.fail_times -= 1
            raise ConnectionError("service down for a while")
        self.delivered.append(
            dict(
                subject=subject,
                message=message,
                sensitive_message=sensitive_message,
                attachment_bytes=attachment.bytes_content if attachment is not None else None,
                attachment_name=attachment.filename if attachment is not None else None,
                kwargs=kwargs,
            )
        )


def test_send_when_up_is_synchronous_and_not_queued():
    notifier = FlakyNotifier()

    notifier.send('subject', 'message', sensitive_message='secret', labels=['a'])

    assert notifier.pending_retry_count == 0
    assert notifier._retry_thread is None
    assert notifier.attempt_thread_names == [threading.current_thread().name]
    assert notifier.delivered == [
        dict(
            subject='subject',
            message='message',
            sensitive_message='secret',
            attachment_bytes=None,
            attachment_name=None,
            kwargs={'labels': ['a']},
        )
    ]


def test_failed_send_is_queued_and_retried_in_background():
    notifier = FlakyNotifier(fail=True)

    notifier.send('subject', 'message', sensitive_message='secret')

    assert notifier.pending_retry_count == 1
    assert notifier.delivered == []
    notifier.fail = False
    assert notifier.wait_for_retries(timeout=5)

    assert len(notifier.delivered) == 1
    delivered = notifier.delivered[0]
    assert delivered['subject'] == 'subject'
    assert delivered['message'].startswith('RETRY! Original from: ')
    assert delivered['message'].endswith('\nmessage')
    assert delivered['sensitive_message'] == 'secret'
    # The delivery that worked was made by the background thread
    assert notifier.attempt_thread_names[-1] == f"{notifier.name}-retry"


def test_retry_thread_ends_when_queue_is_empty():
    notifier = FlakyNotifier(fail_times=1)

    notifier.send('subject', 'message')
    assert notifier.wait_for_retries(timeout=5)

    assert notifier._retry_thread is None
    assert f"{notifier.name}-retry" not in [t.name for t in threading.enumerate()]
    # A later failure starts a new thread
    notifier.fail = True
    notifier.send('again', 'message')
    assert notifier._retry_thread is not None and notifier._retry_thread.is_alive()
    notifier.fail = False
    assert notifier.wait_for_retries(timeout=5)


def test_throw_exception_raises_for_synchronous_send_and_does_not_queue():
    notifier = FlakyNotifier(fail=True)

    with pytest.raises(ConnectionError):
        notifier.send('subject', 'message', throw_exception=True)

    assert notifier.pending_retry_count == 0
    assert notifier._retry_thread is None


def test_send_is_queued_when_earlier_sends_are_waiting_and_order_is_kept():
    notifier = FlakyNotifier(fail=True, retry_interval_seconds=0.05)
    caller = threading.current_thread().name

    notifier.send('first', 'm1')
    notifier.send('second', 'm2')
    notifier.send('third', 'm3', throw_exception=True)  # Queued anyway. No exception is raised.

    # Only the first send was attempted by the calling thread. The others went straight to the queue.
    assert notifier.attempt_thread_names.count(caller) == 1
    assert notifier.pending_retry_count == 3

    notifier.fail = False
    assert notifier.wait_for_retries(timeout=5)

    assert [d['subject'] for d in notifier.delivered] == ['first', 'second', 'third']


def test_send_after_queue_empties_is_synchronous_again():
    notifier = FlakyNotifier(fail_times=1)
    notifier.send('first', 'm1')
    assert notifier.wait_for_retries(timeout=5)
    notifier.attempt_thread_names.clear()

    notifier.send('second', 'm2')

    assert notifier.attempt_thread_names == [threading.current_thread().name]
    assert notifier.delivered[-1]['message'] == 'm2'


def test_attachment_content_is_copied_when_queued():
    notifier = FlakyNotifier(fail=True)
    attachment_file = io.BytesIO(b'attachment data')
    attachment = NotifierAttachment(attachment_file, filename='report.txt')

    notifier.send('subject', 'message', attachment=attachment)
    attachment_file.close()  # Callers will often close their file as soon as send returns
    notifier.fail = False
    assert notifier.wait_for_retries(timeout=5)

    assert notifier.delivered[0]['attachment_bytes'] == b'attachment data'
    assert notifier.delivered[0]['attachment_name'] == 'report.txt'


def test_unreadable_deprecated_tuple_attachment_is_dropped_but_notification_is_still_retried(caplog):
    notifier = FlakyNotifier(fail=True)
    attachment_file = io.BytesIO(b'attachment data')
    attachment_file.close()

    with caplog.at_level(logging.WARNING):
        notifier.send('subject', 'message', attachment=(attachment_file, 'report.txt'))
    notifier.fail = False
    assert notifier.wait_for_retries(timeout=5)

    assert notifier.delivered[0]['subject'] == 'subject'
    assert notifier.delivered[0]['attachment_bytes'] is None
    assert 'could not be read' in caplog.text


def test_large_attachment_kept_in_a_temporary_file_is_retried():
    notifier = FlakyNotifier(fail=True)
    attachment_file = io.BytesIO(b'0123456789' * 100)
    attachment = NotifierAttachment(attachment_file, filename='big.txt', spill_to_disk_bytes=10)
    attachment_file.close()
    assert attachment._temp_path is not None

    notifier.send('subject', 'message', attachment=attachment)
    notifier.fail = False
    assert notifier.wait_for_retries(timeout=5)

    assert notifier.delivered[0]['attachment_bytes'] == b'0123456789' * 100
    assert notifier.delivered[0]['attachment_name'] == 'big.txt'


def test_extra_arguments_are_copied_when_queued():
    notifier = FlakyNotifier(fail=True)
    labels = ['a']

    notifier.send('subject', 'message', labels=labels, priority='High')
    labels.append('changed after send')
    notifier.fail = False
    assert notifier.wait_for_retries(timeout=5)

    assert notifier.delivered[0]['kwargs'] == {'labels': ['a'], 'priority': 'High'}


def test_notifications_are_dropped_after_the_retry_time_limit(caplog):
    notifier = FlakyNotifier(fail=True, retry_time_limit_seconds=0.1)

    with caplog.at_level(logging.WARNING):
        notifier.send('subject', 'message')
        assert notifier.wait_for_retries(timeout=5)

    assert notifier.delivered == []
    assert notifier.pending_retry_count == 0
    assert "Notification 'subject'" in caplog.text and 'was dropped' in caplog.text


def test_exit_grace_period_wakes_the_retry_thread_to_try_again_immediately():
    # The normal retry interval is so long that only the exit request can cause the second retry
    notifier = FlakyNotifier(
        fail_times=2,
        retry_interval_seconds=60,
        exit_retry_interval_seconds=0.05,
        exit_grace_seconds=5,
    )
    notifier.send('subject', 'message')
    started = time.monotonic()

    thread = notifier._begin_exit()
    assert thread is not None
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert [d['subject'] for d in notifier.delivered] == ['subject']
    assert time.monotonic() - started < 4


def test_exit_grace_period_ends_and_drops_what_is_left(caplog):
    notifier = FlakyNotifier(
        fail=True,
        retry_interval_seconds=60,
        exit_retry_interval_seconds=0.05,
        exit_grace_seconds=0.3,
    )
    notifier.send('subject', 'message')
    started = time.monotonic()

    with caplog.at_level(logging.WARNING):
        thread = notifier._begin_exit()
        thread.join(timeout=10)

    assert not thread.is_alive()
    assert time.monotonic() - started < 4
    assert notifier.pending_retry_count == 0
    assert 'grace period ended' in caplog.text


def test_begin_exit_with_nothing_queued_does_nothing():
    assert FlakyNotifier()._begin_exit() is None


def test_retries_are_enabled_by_default():
    assert FlakyNotifier().retry_enabled is True


def test_retry_disabled_sends_directly_and_raises_on_failure():
    notifier = FlakyNotifier(fail=True, retry_enabled=False)

    # throw_exception has no effect when the retries are disabled
    with pytest.raises(ConnectionError):
        notifier.send('subject', 'message', labels=['a'])
    with pytest.raises(ConnectionError):
        notifier.send('subject', 'message', throw_exception=False)

    assert notifier.pending_retry_count == 0
    assert notifier._retry_thread is None
    assert notifier.delivered == []


def test_retry_disabled_delivers_message_unchanged():
    notifier = FlakyNotifier(retry_enabled=False)

    notifier.send('subject', 'message', sensitive_message='secret', labels=['a'])

    assert notifier.delivered[0]['message'] == 'message'
    assert notifier.delivered[0]['sensitive_message'] == 'secret'
    assert notifier.delivered[0]['kwargs'] == {'labels': ['a']}
    assert notifier.attempt_thread_names == [threading.current_thread().name]


def test_mixin_requires_raw_send():
    class Incomplete(NotifierRetryMixin, NotifierBase):
        pass

    with pytest.raises(NotImplementedError):
        Incomplete().send('subject', 'message', throw_exception=True)


def test_deprecated_tuple_attachment_is_copied_when_queued():
    notifier = FlakyNotifier(fail=True)
    attachment_file = io.BytesIO(b'attachment data')

    notifier.send('subject', 'message', attachment=(attachment_file, 'old_style.txt'))
    attachment_file.close()
    notifier.fail = False
    assert notifier.wait_for_retries(timeout=5)

    assert notifier.delivered[0]['attachment_bytes'] == b'attachment data'
    assert notifier.delivered[0]['attachment_name'] == 'old_style.txt'


def test_extra_arguments_that_cannot_be_copied_are_passed_on_as_is():
    notifier = FlakyNotifier(fail=True)
    lock = threading.Lock()  # Locks can't be deep copied

    notifier.send('subject', 'message', lock=lock)
    notifier.fail = False
    assert notifier.wait_for_retries(timeout=5)

    assert notifier.delivered[0]['kwargs']['lock'] is lock


def test_wait_for_retries_times_out_while_notifications_are_still_waiting():
    notifier = FlakyNotifier(fail=True, retry_interval_seconds=60)
    notifier.send('subject', 'message')

    assert notifier.wait_for_retries(timeout=0.1) is False
    assert notifier.pending_retry_count == 1

    notifier.fail = False
    notifier._retry_wake.set()
    assert notifier.wait_for_retries(timeout=5) is True


def test_wait_for_retries_with_nothing_queued():
    assert FlakyNotifier().wait_for_retries(timeout=0.1) is True


def test_abandon_queued_notifications_logs_and_empties_the_queue(caplog):
    notifier = FlakyNotifier(fail=True, retry_interval_seconds=60)
    notifier.send('first', 'm1')
    notifier.send('second', 'm2')
    assert notifier.pending_retry_count == 2

    with caplog.at_level(logging.ERROR):
        notifier._abandon_queued_notifications()

    assert notifier.pending_retry_count == 0
    assert "Notification 'first'" in caplog.text and "Notification 'second'" in caplog.text
    assert caplog.text.count('was dropped') == 2

    # Stop the retry thread
    notifier.fail = False
    notifier._retry_wake.set()
    assert notifier.wait_for_retries(timeout=5)


def test_atexit_function_waits_for_deliveries(caplog):
    notifier = FlakyNotifier(
        fail_times=2,
        retry_interval_seconds=60,
        exit_retry_interval_seconds=0.05,
        exit_grace_seconds=5,
    )
    notifier.send('subject', 'message')

    _finish_retries_at_exit()

    assert [d['subject'] for d in notifier.delivered] == ['subject']
    assert notifier.pending_retry_count == 0


def test_atexit_function_gives_up_after_the_grace_period(caplog):
    notifier = FlakyNotifier(
        fail=True,
        retry_interval_seconds=60,
        exit_retry_interval_seconds=0.05,
        exit_grace_seconds=0.3,
    )
    notifier.send('subject', 'message')

    with caplog.at_level(logging.ERROR):
        started = time.monotonic()
        _finish_retries_at_exit()

    assert time.monotonic() - started < 4
    assert notifier.pending_retry_count == 0
    assert notifier.delivered == []
    assert 'grace period ended' in caplog.text


def test_atexit_function_with_nothing_queued_returns_immediately():
    notifier = FlakyNotifier()
    notifier.send('subject', 'message')

    started = time.monotonic()
    _finish_retries_at_exit()

    assert time.monotonic() - started < 1


_EXIT_SCRIPT = """
import sys
from bi_etl.notifiers.notifier_base import NotifierBase
from bi_etl.notifiers.notifier_retry import NotifierRetryMixin


class Notifier(NotifierRetryMixin, NotifierBase):
    calls = 0

    def _raw_send(self, subject, message, **kwargs):
        Notifier.calls += 1
        if Notifier.calls <= {fail_calls}:
            raise ConnectionError("down")
        print(f"DELIVERED on call {{Notifier.calls}}", flush=True)


notifier = Notifier(
    retry_interval_seconds=60,
    exit_retry_interval_seconds=0.1,
    exit_grace_seconds={grace},
)
notifier.send("subject", "message")
print("MAIN DONE", flush=True)
"""


def _run_exit_script(*, fail_calls: int, grace: float) -> tuple[subprocess.CompletedProcess, float]:
    started = time.monotonic()
    result = subprocess.run(
        [sys.executable, '-c', _EXIT_SCRIPT.format(fail_calls=fail_calls, grace=grace)],
        cwd=PACKAGE_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result, time.monotonic() - started


def test_program_exit_waits_for_the_retry_thread_to_deliver():
    # Calls 1 (the synchronous send) and 2 (the first background retry) fail. The delivery is made after main is done.
    result, elapsed = _run_exit_script(fail_calls=2, grace=20)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ['MAIN DONE', 'DELIVERED on call 3']
    assert elapsed < 15  # It did not wait for the whole grace period or the 60 second retry interval


def test_program_exit_gives_up_after_the_grace_period():
    result, elapsed = _run_exit_script(fail_calls=1000, grace=1)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ['MAIN DONE']
    assert 'grace period ended' in result.stderr
    assert elapsed < 15