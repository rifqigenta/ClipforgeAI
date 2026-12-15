from contextlib import contextmanager
from threading import BoundedSemaphore, Event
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

    @contextmanager
    def acquire(self) -> Iterator[None]:
        self._semaphore.acquire()
        try:
            yield
        finally:
            self._semaphore.release()

    @contextmanager
    def try_acquire(self) -> Iterator[bool]:
        """Yield whether a permit was acquired immediately; release it on exit."""
        acquired = self._semaphore.acquire(blocking=False)
        try:
            yield acquired
        finally:
            if acquired:
                self._semaphore.release()

    @contextmanager
    def acquire_cancellable(
        self,
        cancel_event: Event,
        poll_interval: float = 0.1,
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
        try:
            yield
        finally:
            self._semaphore.release()


media_resource_limiter = MediaResourceLimiter()
