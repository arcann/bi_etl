"""
Background retries for notifications that could not be delivered immediately.

Add :class:`NotifierRetryMixin` in front of a notifier class and rename that class's ``send`` method to
``_raw_send``. The mixin then provides ``send``::

    class Slack(NotifierRetryMixin, NotifierBase):
        def _raw_send(self, subject, message, sensitive_message=None, attachment=None, **kwargs):
            ...  # deliver the notification, raise an exception on failure

How a notification is handled:

* If no earlier notification is waiting to be retried, it is sent immediately (synchronously).
  If that send fails, it is queued for retry instead of raising (unless ``throw_exception`` is True).
* If any earlier notification is still waiting to be retried, the new notification is queued behind it,
  so that notifications are delivered in the order they were sent.
* A background thread retries the oldest queued notification until it is delivered (or it has been
  waiting longer than ``retry_time_limit_seconds``). The thread ends when the queue is empty.
* When the python program exits, the thread is kept alive for up to ``exit_grace_seconds`` more seconds
  to try to deliver anything that is still queued. Anything still queued after that is logged and dropped.

The retries can be turned off with the ``retry_enabled`` setting. Then ``send`` just calls ``_raw_send`` and any
exception is raised to the caller.
"""
import atexit
import copy
import threading
import time
import weakref
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from bi_etl.notifiers.notifier_base import NotifierAttachment

# Every instance that has the mixin, so that one atexit function can give all of them time to finish.
_notifiers_with_retries: "weakref.WeakSet[NotifierRetryMixin]" = weakref.WeakSet()


@dataclass
class QueuedNotification:
    """A notification that is waiting to be delivered by the retry thread."""

    subject: str
    message: str
    sensitive_message: Optional[str]
    attachment: Optional[NotifierAttachment]
    extra_args: dict[str, Any]
    """Any additional keyword arguments that were passed to ``send`` (e.g. Jira labels)."""
    original_time: datetime
    queued_at: float
    """:func:`time.monotonic` value from when the notification was queued."""
    attempts: int = 1


class NotifierRetryMixin:
    """
    Adds background retries to a notifier.

    Must be listed before the notifier base class: ``class Slack(NotifierRetryMixin, NotifierBase)``.
    The class that uses the mixin implements ``_raw_send`` (see :meth:`_raw_send`) instead of ``send``.
    """

    #: False to turn the retries off. ``send`` then calls ``_raw_send`` directly and raises any exception.
    retry_enabled: bool = True

    #: Seconds to wait between attempts to deliver the oldest queued notification.
    retry_interval_seconds: float = 30.0

    #: Seconds a notification can wait in the queue before it is given up on and dropped.
    retry_time_limit_seconds: float = 30 * 60.0

    #: Seconds to keep trying to deliver queued notifications after the python program exits.
    exit_grace_seconds: float = 30.0

    #: Seconds between attempts during the exit grace period (or ``retry_interval_seconds`` if that is less).
    exit_retry_interval_seconds: float = 5.0

    def __init__(
            self,
            *args,
            retry_enabled: Optional[bool] = None,
            retry_interval_seconds: Optional[float] = None,
            retry_time_limit_seconds: Optional[float] = None,
            exit_grace_seconds: Optional[float] = None,
            exit_retry_interval_seconds: Optional[float] = None,
            **kwargs
    ):
        """
        Set up the retry queue. Any arguments that are not for the mixin are passed on to the next class.

        Parameters
        ----------
        *args
            Passed on to the next class in the MRO (normally :class:`~bi_etl.notifiers.notifier_base.NotifierBase`).
        retry_enabled:
            Overrides the class attribute of the same name.
        retry_interval_seconds:
            Overrides the class attribute of the same name.
        retry_time_limit_seconds:
            Overrides the class attribute of the same name.
        exit_grace_seconds:
            Overrides the class attribute of the same name.
        exit_retry_interval_seconds:
            Overrides the class attribute of the same name.
        **kwargs
            Passed on to the next class in the MRO.
        """
        if retry_enabled is not None:
            self.retry_enabled = retry_enabled
        if retry_interval_seconds is not None:
            self.retry_interval_seconds = retry_interval_seconds
        if retry_time_limit_seconds is not None:
            self.retry_time_limit_seconds = retry_time_limit_seconds
        if exit_grace_seconds is not None:
            self.exit_grace_seconds = exit_grace_seconds
        if exit_retry_interval_seconds is not None:
            self.exit_retry_interval_seconds = exit_retry_interval_seconds

        self._retry_lock = threading.Lock()
        self._retry_queue: deque[QueuedNotification] = deque()
        self._retry_thread: Optional[threading.Thread] = None
        self._retry_wake = threading.Event()
        # Set (as a time.monotonic value) once the python program is exiting
        self._retry_exit_deadline: Optional[float] = None
        _notifiers_with_retries.add(self)
        super().__init__(*args, **kwargs)

    # The signature matches NotifierBase.send so that callers do not need to change.
    # noinspection PyUnresolvedReferences
    def send(
            self,
            subject: str,
            message: str,
            sensitive_message: Optional[str] = None,
            attachment: Optional[NotifierAttachment] = None,
            throw_exception: bool = False,
            **kwargs
    ):
        """
        Send a notification now, or queue it for background retries.

        If ``retry_enabled`` is False, this calls :meth:`_raw_send` and any exception is raised
        (``throw_exception`` has no effect).

        Otherwise, if notifications are already waiting to be retried this one is queued behind them,
        even if ``throw_exception`` is True. If not, it is sent synchronously with :meth:`_raw_send`.
        If that fails it is queued, unless ``throw_exception`` is True in which case the exception is raised.

        Parameters
        ----------
        subject:
            Subject of the notification.
        message:
            Message text.
        sensitive_message:
            Optional additional text that only some notifiers will include.
        attachment:
            Optional attachment. The content is copied if the notification has to be queued.
        throw_exception:
            True to raise the exception if a synchronous send fails.
        **kwargs
            Additional arguments for the specific notifier. These are passed on to :meth:`_raw_send`.
        """
        if not self.retry_enabled:
            self._raw_send(
                subject=subject,
                message=message,
                sensitive_message=sensitive_message,
                attachment=attachment,
                **kwargs
            )
            return

        notification_args = dict(
            subject=subject,
            message=message,
            sensitive_message=sensitive_message,
            attachment=attachment,
            extra_args=kwargs,
            original_time=datetime.now(),
        )
        with self._retry_lock:
            if self._retry_queue:
                self._enqueue_locked(**notification_args)
                self.log.info(
                    f"Notification '{subject}' queued behind {len(self._retry_queue) - 1} "
                    f"notification(s) waiting to be retried"
                )
                return

        try:
            self._raw_send(
                subject=subject,
                message=message,
                sensitive_message=sensitive_message,
                attachment=attachment,
                **kwargs
            )
        except Exception as e:
            if throw_exception:
                raise
            self.log.warning(f"Notification '{subject}' was not delivered ({e!r}). Queued for retry.")
            with self._retry_lock:
                self._enqueue_locked(**notification_args)

    def _raw_send(
            self,
            subject: str,
            message: str,
            sensitive_message: Optional[str] = None,
            attachment: Optional[NotifierAttachment] = None,
            **kwargs
    ):
        """
        Deliver one notification. Implemented by the notifier that uses the mixin.

        Parameters
        ----------
        subject:
            Subject of the notification.
        message:
            Message text.
        sensitive_message:
            Optional additional text that only some notifiers will include.
        attachment:
            Optional attachment.
        **kwargs
            Additional arguments that were passed to ``send``.

        Raises
        ------
        NotImplementedError
            Always, in the mixin.
        Exception
            Implementations must raise an exception if the notification was not delivered.
        """
        raise NotImplementedError(f"{self.__class__.__name__} must implement _raw_send")

    @property
    def pending_retry_count(self) -> int:
        """
        The number of notifications that are waiting to be delivered by the background thread.

        Returns
        -------
        int
            The queue length.
        """
        with self._retry_lock:
            return len(self._retry_queue)

    def wait_for_retries(self, timeout: Optional[float] = None) -> bool:
        """
        Wait for the background thread to deliver (or give up on) everything that is queued.

        Parameters
        ----------
        timeout:
            Maximum seconds to wait. None to wait without a limit.

        Returns
        -------
        bool
            True if no notifications are waiting any more.
        """
        with self._retry_lock:
            thread = self._retry_thread
        if thread is not None:
            thread.join(timeout)
        return self.pending_retry_count == 0

    @staticmethod
    def _snapshot_attachment(attachment: Any) -> Optional[NotifierAttachment]:
        """
        Get an attachment that is still available after the caller has closed its file.

        A :class:`~bi_etl.notifiers.notifier_base.NotifierAttachment` copies its content when it is created
        (into a temporary file if it is large), so it is used as is.

        Parameters
        ----------
        attachment:
            A :class:`~bi_etl.notifiers.notifier_base.NotifierAttachment`, or the deprecated
            ``(file, filename)`` tuple that some notifiers still accept.

        Returns
        -------
        NotifierAttachment
            The attachment. For the tuple form it is a new attachment with a copy of the file content.
            None if there was no attachment.

        Raises
        ------
        ValueError
            If the file in the tuple form can't be read, for example because it is already closed.
        """
        if attachment is None:
            return None
        if isinstance(attachment, tuple):
            io_reader, filename = attachment
            attachment = NotifierAttachment(io_reader, filename=filename)
        return attachment

    def _enqueue_locked(
            self,
            *,
            subject: str,
            message: str,
            sensitive_message: Optional[str],
            attachment: Any,
            extra_args: dict[str, Any],
            original_time: datetime,
    ):
        """
        Add a notification to the retry queue and make sure the retry thread is running.

        The caller must hold ``_retry_lock``.

        Parameters
        ----------
        subject:
            Subject of the notification.
        message:
            Message text. The original time is added to it so that the reader knows it was delayed.
        sensitive_message:
            Optional additional text that only some notifiers will include.
        attachment:
            Optional attachment. Its content is copied.
        extra_args:
            Additional keyword arguments for ``_raw_send``. These are copied.
        original_time:
            When ``send`` was called.
        """
        try:
            attachment_copy = self._snapshot_attachment(attachment)
        except (OSError, ValueError) as e:
            self.log.warning(f"Attachment for '{subject}' could not be read and will not be retried: {e!r}")
            attachment_copy = None

        try:
            extra_args_copy = copy.deepcopy(extra_args)
        except Exception:
            extra_args_copy = dict(extra_args)

        self._retry_queue.append(
            QueuedNotification(
                subject=subject,
                message=f"RETRY! Original from: {original_time}\n{message}",
                sensitive_message=sensitive_message,
                attachment=attachment_copy,
                extra_args=extra_args_copy,
                original_time=original_time,
                queued_at=time.monotonic(),
            )
        )
        if self._retry_thread is None or not self._retry_thread.is_alive():
            # A daemon thread so that a program that is stuck retrying can't keep python from exiting.
            # The atexit function below gives it time to finish.
            self._retry_thread = threading.Thread(
                target=self._retry_loop,
                name=f"{self.name}-retry",
                daemon=True,
            )
            self._retry_thread.start()

    def _retry_wait_seconds(self) -> float:
        """
        Get how long to wait before the next attempt.

        Returns
        -------
        float
            ``retry_interval_seconds``, or a shorter time during the exit grace period.
        """
        if self._retry_exit_deadline is None:
            return self.retry_interval_seconds
        remaining = max(self._retry_exit_deadline - time.monotonic(), 0.0)
        return min(self.exit_retry_interval_seconds, self.retry_interval_seconds, remaining)

    def _drop_locked(self, notifications: list[QueuedNotification], *, reason: str):
        """
        Log notifications that are being given up on.

        The caller must hold ``_retry_lock`` and must have already removed them from the queue.

        Parameters
        ----------
        notifications:
            The notifications that were dropped.
        reason:
            Why they were dropped.
        """
        for notification in notifications:
            self.log.error(
                f"Notification '{notification.subject}' from {notification.original_time} "
                f"was dropped after {notification.attempts} attempt(s): {reason}"
            )

    def _retry_loop(self):
        """Deliver the queued notifications in order. Ends when the queue is empty."""
        while True:
            with self._retry_lock:
                # Items are in the order they were queued, so only the oldest can be too old
                too_old = []
                while self._retry_queue and (
                        time.monotonic() - self._retry_queue[0].queued_at > self.retry_time_limit_seconds
                ):
                    too_old.append(self._retry_queue.popleft())
                self._drop_locked(too_old, reason=f"older than {self.retry_time_limit_seconds} seconds")

                if (
                        self._retry_exit_deadline is not None
                        and time.monotonic() >= self._retry_exit_deadline
                        and self._retry_queue
                ):
                    out_of_time = list(self._retry_queue)
                    self._retry_queue.clear()
                    self._drop_locked(out_of_time, reason="the program exited and the grace period ended")

                if not self._retry_queue:
                    # Done while holding the lock so that send() can't queue an item that nobody will retry
                    self._retry_thread = None
                    return
                notification = self._retry_queue[0]

            try:
                self._raw_send(
                    subject=notification.subject,
                    message=notification.message,
                    sensitive_message=notification.sensitive_message,
                    attachment=notification.attachment,
                    **notification.extra_args
                )
            except Exception as e:
                notification.attempts += 1
                self.log.warning(
                    f"Retry {notification.attempts - 1} of notification '{notification.subject}' failed ({e!r})"
                )
                self._retry_wake.wait(self._retry_wait_seconds())
                self._retry_wake.clear()
            else:
                with self._retry_lock:
                    # Only this thread removes from the queue, so the oldest item is still the one we sent
                    self._retry_queue.popleft()
                self.log.info(
                    f"Notification '{notification.subject}' delivered on attempt {notification.attempts}"
                )

    def _begin_exit(self) -> Optional[threading.Thread]:
        """
        Start the exit grace period and wake the retry thread so that it tries again right away.

        Returns
        -------
        Optional[threading.Thread]
            The retry thread, or None if nothing is waiting to be retried.
        """
        with self._retry_lock:
            thread = self._retry_thread
            if thread is not None:
                self._retry_exit_deadline = time.monotonic() + self.exit_grace_seconds
        if thread is not None:
            self._retry_wake.set()
        return thread

    def _abandon_queued_notifications(self):
        """
        Drop and log every notification that is still queued.

        Used at the end of the exit grace period by the thread that is running the atexit functions.
        The retry thread would do the same, but it may be killed by python's shutdown before it gets to it.
        """
        with self._retry_lock:
            remaining = list(self._retry_queue)
            self._retry_queue.clear()
            self._drop_locked(remaining, reason="the program exited and the grace period ended")


@atexit.register
def _finish_retries_at_exit():
    """
    Give every notifier with queued notifications up to ``exit_grace_seconds`` more seconds to deliver them.

    Registered with :mod:`atexit`. The retry threads are daemon threads, which keep running while the
    atexit functions run, so this only has to wait for them. Whatever is not delivered by then is logged and dropped.
    """
    started = []
    for notifier in list(_notifiers_with_retries):
        thread = notifier._begin_exit()
        if thread is not None:
            started.append((notifier, time.monotonic() + notifier.exit_grace_seconds, thread))
    for notifier, deadline, thread in started:
        thread.join(max(deadline - time.monotonic(), 0.0))
        notifier._abandon_queued_notifications()