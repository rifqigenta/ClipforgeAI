from contextlib import contextmanager
from threading import BoundedSemaphore
from typing import Iterator


DEFAULT_MEDIA_CONCURRENCY = 1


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


media_resource_limiter = MediaResourceLimiter()
