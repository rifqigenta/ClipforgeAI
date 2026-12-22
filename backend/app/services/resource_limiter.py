from contextlib import contextmanager
from re import fullmatch
from threading import BoundedSemaphore, Event, Lock
from time import monotonic
from typing import Iterator


DEFAULT_MEDIA_CONCURRENCY = 1


class ResourceWaitCancelled(Exception):
    """A cancellable background operation stopped before acquiring a permit."""


class MediaResourceLimiter:
    """Serialize memory- and CPU-heavy local media work within this process."""

    def __init__(self, max_concurrent: int = DEFAULT_MEDIA_CONCURRENCY) -> None:
        if max_concurrent < 1:
            raise ValueError("Media concurrency must be positive.")
        self._semaphore = BoundedSemaphore(max_concurrent)
        self._state_lock = Lock()
        self._active: dict[int, tuple[str, float]] = {}
        self._next_token = 0

    def active_operations(self) -> tuple[tuple[str, float], ...]:
        """Return safe operation labels and permit age for diagnostics."""
        now = monotonic()
        with self._state_lock:
            return tuple((operation, max(0.0, now - started)) for operation, started in self._active.values())

    def _register(self, operation: str) -> int:
        if not isinstance(operation, str) or fullmatch(r"[a-z][a-z0-9_]{0,47}", operation) is None:
            raise ValueError("Media operation label must be a short lowercase identifier.")
        with self._state_lock:
            self._next_token += 1
            token = self._next_token
            self._active[token] = (operation, monotonic())
            return token

    def _unregister(self, token: int) -> None:
        with self._state_lock:
            self._active.pop(token, None)

    @contextmanager
    def acquire(self, operation: str = "media_processing") -> Iterator[None]:
        self._semaphore.acquire()
        token = None
        try:
            token = self._register(operation)
            yield
        finally:
            if token is not None:
                self._unregister(token)
            self._semaphore.release()

    @contextmanager
    def try_acquire(self, operation: str = "media_processing") -> Iterator[bool]:
        """Yield whether a permit was acquired immediately; release it on exit."""
        acquired = self._semaphore.acquire(blocking=False)
        token = None
        try:
            if acquired:
                token = self._register(operation)
            yield acquired
        finally:
            if token is not None:
                self._unregister(token)
            if acquired:
                self._semaphore.release()

    @contextmanager
    def acquire_cancellable(
        self,
        cancel_event: Event,
        poll_interval: float = 0.1,
        operation: str = "media_processing",
    ) -> Iterator[None]:
        """Wait in a worker thread while remaining responsive to job cancellation."""
        if poll_interval <= 0:
            raise ValueError("Resource wait polling interval must be positive.")
        acquired = False
        while not cancel_event.is_set():
            acquired = self._semaphore.acquire(timeout=poll_interval)
            if acquired:
                break
        if not acquired or cancel_event.is_set():
            if acquired:
                self._semaphore.release()
            raise ResourceWaitCancelled("Cancelled while waiting for the media permit.")
        token = None
        try:
            token = self._register(operation)
            yield
        finally:
            if token is not None:
                self._unregister(token)
            self._semaphore.release()


media_resource_limiter = MediaResourceLimiter()
