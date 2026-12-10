"""Monitoring thread and manager for Find My iPhone service."""

from collections.abc import Callable
from datetime import datetime, timedelta
import logging
import math
import threading

MIN_REFRESH_INTERVAL_SECONDS: float = 1.0
#: Seconds between background Find My refreshes when the caller does not pick
#: one. Passing ``refresh_interval=None`` disables the monitor thread instead.
DEFAULT_REFRESH_INTERVAL: float = 5.0 * 60.0


_LOGGER: logging.Logger = logging.getLogger(__name__)


def validate_refresh_interval(refresh_interval: float | None) -> float | None:
    """Validate refresh interval; ``None`` disables the monitor thread."""
    if refresh_interval is None:
        return None
    if isinstance(refresh_interval, bool) or not isinstance(
        refresh_interval, (int, float)
    ):
        raise ValueError(
            "refresh_interval must be a positive number, or None to disable the monitor"
        )
    if not math.isfinite(refresh_interval):
        raise ValueError("refresh_interval must be a finite positive number")
    if refresh_interval < MIN_REFRESH_INTERVAL_SECONDS:
        raise ValueError(
            f"refresh_interval must be at least {MIN_REFRESH_INTERVAL_SECONDS:g}s "
            "or None to disable the monitor"
        )
    try:
        datetime.now() + timedelta(seconds=refresh_interval)
    except OverflowError as exc:
        raise ValueError(
            "refresh_interval is too large for a valid monitor deadline"
        ) from exc
    return float(refresh_interval)


class MonitoringThread(threading.Thread):
    """Monitor thread for Find My iPhone service."""

    def __init__(
        self,
        interval: float,
        callback: Callable[[bool], None],
        locate: bool = False,
    ) -> None:
        super().__init__(daemon=True)
        self._interval: float = interval
        self._callback: Callable[[bool], None] = callback
        self._stop_event: threading.Event = threading.Event()
        self._locate: bool = locate
        self._next_event: datetime = datetime.min

    def run(self) -> None:
        """Run the monitor thread."""
        self._next_event = datetime.now() + timedelta(seconds=self._interval)
        while not self._stop_event.wait(timeout=self._interval):
            if self._next_event < datetime.now():
                try:
                    self._callback(self._locate)
                except Exception as exc:
                    _LOGGER.debug("FindMyiPhone monitor thread error: %s", exc)
                self._next_event = datetime.now() + timedelta(seconds=self._interval)

    def request_stop(self) -> None:
        """Ask the monitor to finish without waiting for its join."""
        self._stop_event.set()

    def stop(self) -> None:
        """Stop the monitor thread."""
        self.request_stop()
        if self is not threading.current_thread() and self.is_alive():
            self.join()

    def stopped(self) -> bool:
        """Check if the monitor thread has been stopped."""
        return not self.is_alive()


class MonitoringThreadManager:
    """Monitor thread manager for Find My iPhone service."""

    def __init__(
        self,
        interval: float | None,
        callback: Callable[[bool], None],
        locate: bool = False,
    ) -> None:
        self._interval: float | None = validate_refresh_interval(interval)
        self._callback: Callable[[bool], None] = callback
        self._locate: bool = locate
        self._thread: MonitoringThread | None = None
        self._stopping: set[MonitoringThread] = set()
        self._stopped_by_caller: bool = False
        self._thread_lock: threading.Lock = threading.Lock()
        self._stopping_lock: threading.Lock = threading.Lock()

    def start(self) -> None:
        """Start the monitor thread and clear any earlier explicit stop."""
        if self._interval is None:
            return

        with self._thread_lock:
            self._stopped_by_caller = False
            self._start_locked(self._interval)

    def _start_locked(self, interval: float) -> None:
        """Start the monitor; the caller holds ``_thread_lock``."""
        if self._thread is not None and not self._thread.stopped():
            return
        self._thread = MonitoringThread(
            interval=interval,
            callback=self._callback,
            locate=self._locate,
        )
        self._thread.start()

    def pause(self) -> None:
        """Stop and join the monitor for an internal refresh.

        Unlike :meth:`stop`, this is not an explicit stop, so the matching
        :meth:`resume` restarts the monitor.
        """
        self._stop_thread()

    def resume(self) -> None:
        """Restart the monitor unless the caller explicitly stopped it."""
        if self._interval is None:
            return

        with self._thread_lock:
            if self._stopped_by_caller:
                return
            self._start_locked(self._interval)

    def stop(self) -> None:
        """Stop the monitor thread until an explicit :meth:`start`."""
        if self._interval is None:
            return

        with self._thread_lock:
            self._stopped_by_caller = True
        self._stop_thread()

    def _stop_thread(self) -> None:
        """Detach, stop and join the monitor without holding the thread lock."""
        if self._interval is None:
            return

        current = threading.current_thread()
        with self._thread_lock:
            thread = self._thread
            if thread is not None:
                if thread is current:
                    return
                self._thread = None
                with self._stopping_lock:
                    self._stopping.add(thread)
        with self._stopping_lock:
            stopping = [item for item in self._stopping if item is not current]
        if isinstance(current, MonitoringThread):
            # A monitor callback must never join another monitor: two callbacks
            # could otherwise wait on each other.
            for item in stopping:
                item.request_stop()
            return
        # Join outside both locks so the monitor callback can still take them.
        while stopping:
            for item in stopping:
                item.stop()
                with self._stopping_lock:
                    self._stopping.discard(item)
            with self._stopping_lock:
                stopping = [item for item in self._stopping if item is not current]

    def stopped(self) -> bool:
        """Check if the monitor thread has been stopped."""
        if self._interval is None:
            return True

        with self._thread_lock:
            return self._thread is None or self._thread.stopped()

    def is_running(self) -> bool:
        """Check if the monitor thread is currently running."""
        if self._interval is None:
            return False

        with self._thread_lock:
            return self._thread is not None and not self._thread.stopped()

    @property
    def interval(self) -> float | None:
        """Get the refresh interval for the monitor thread."""
        return self._interval
