from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import math
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Lock, RLock, Thread
from time import monotonic
from typing import Callable
from uuid import uuid4


DEFAULT_WORKERS = 1
DEFAULT_QUEUE_CAPACITY = 2
DEFAULT_JOB_HISTORY = 1000
DEFAULT_SHUTDOWN_TIMEOUT_SECONDS = 10.0
JOB_STATES = {"queued", "processing", "completed", "failed"}
logger = logging.getLogger(__name__)


class JobQueueFull(Exception):
    pass


class JobManagerStopped(Exception):
    pass


class InvalidJobReservation(Exception):
    pass


@dataclass
class _JobRecord:
    job_id: str
    status: str
    created_at: str
    started_at: str | None = None
    completed_at: str | None = None
    output_filename: str | None = None
    error: str | None = None
    result_metadata: dict | None = None

    def snapshot(self) -> dict:
        result = {
            "job_id": self.job_id,
            "status": self.status,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
        }
        if self.status == "completed" and self.output_filename is not None:
            result["output_filename"] = self.output_filename
        if self.status == "failed" and self.error is not None:
            result["error"] = self.error
        if self.result_metadata is not None:
            result["metadata"] = deepcopy(self.result_metadata)
        return result


class InProcessJobManager:
    """Bounded, thread-safe in-memory manager for local background jobs."""

    def __init__(
        self,
        max_workers: int = DEFAULT_WORKERS,
        queue_capacity: int = DEFAULT_QUEUE_CAPACITY,
        max_history: int = DEFAULT_JOB_HISTORY,
        shutdown_timeout: float = DEFAULT_SHUTDOWN_TIMEOUT_SECONDS,
    ) -> None:
        if max_workers < 1 or queue_capacity < 1:
            raise ValueError("Worker and queue capacities must be positive.")
        if max_history < max_workers + queue_capacity:
            raise ValueError("Job history must fit all active and queued jobs.")
        if not math.isfinite(shutdown_timeout) or shutdown_timeout < 0:
            raise ValueError("Shutdown timeout must be finite and non-negative.")

        self._capacity = max_workers + queue_capacity
        self._queue: Queue = Queue(maxsize=self._capacity)
        self._max_workers = max_workers
        self._max_history = max_history
        self._shutdown_timeout = shutdown_timeout
        self._jobs: OrderedDict[str, _JobRecord] = OrderedDict()
        self._reservations: set[str] = set()
        self._workers: list[Thread] = []
        self._live_workers = 0
        self._lock = RLock()
        self._shutdown_lock = Lock()
        self._started = False
        self._accepting = False

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            self._accepting = True
            self._workers = [
                Thread(
                    target=self._worker,
                    name=f"clipforge-clip-worker-{index + 1}",
                    daemon=True,
                )
                for index in range(self._max_workers)
            ]
            self._live_workers = len(self._workers)
            for worker in self._workers:
                worker.start()

    def reserve(self) -> str:
        """Reserve one of the bounded active-plus-waiting admission slots."""
        with self._lock:
            if not self._accepting:
                raise JobManagerStopped("Job manager is not accepting work.")
            self._prune_history()
            in_flight = sum(
                record.status in {"queued", "processing"}
                for record in self._jobs.values()
            )
            if in_flight + len(self._reservations) >= self._capacity:
                raise JobQueueFull("Clip job queue is full.")
            reservation = uuid4().hex
            self._reservations.add(reservation)
            return reservation

    def release(self, reservation: str) -> None:
        with self._lock:
            self._reservations.discard(reservation)

    def submit_reserved(
        self,
        reservation: str,
        operation: Callable[[], str],
        error_message: str = "Job failed.",
        result_metadata: dict | None = None,
    ) -> dict:
        with self._lock:
            if not self._accepting:
                self._reservations.discard(reservation)
                raise JobManagerStopped("Job manager is not accepting work.")
            if reservation not in self._reservations:
                raise InvalidJobReservation("Job admission reservation is invalid.")
            self._reservations.remove(reservation)

            self._prune_history()
            job_id = uuid4().hex
            record = _JobRecord(
                job_id=job_id,
                status="queued",
                created_at=self._now(),
                result_metadata=deepcopy(result_metadata) if result_metadata is not None else None,
            )
            initial_status = record.snapshot()
            self._jobs[job_id] = record
            try:
                self._queue.put_nowait((job_id, operation, error_message))
            except Full as error:
                del self._jobs[job_id]
                raise JobQueueFull("Clip job queue is full.") from error
            return initial_status

    def submit(
        self,
        operation: Callable[[], str],
        error_message: str = "Job failed.",
    ) -> dict:
        reservation = self.reserve()
        try:
            return self.submit_reserved(reservation, operation, error_message)
        except BaseException:
            self.release(reservation)
            raise

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            record = self._jobs.get(job_id)
            return record.snapshot() if record is not None else None

    def shutdown(self) -> None:
        """Stop admission and wait at most the configured deadline for workers.

        Queued jobs fail immediately. A task still running at the deadline remains
        `processing`; its daemon worker may finish it later, but cannot accept work.
        """
        with self._shutdown_lock:
            with self._lock:
                if not self._started:
                    return
                self._accepting = False
                self._reservations.clear()
                self._fail_queued_locked(
                    "Job stopped because the application is shutting down."
                )
                workers = list(self._workers)

            deadline = monotonic() + self._shutdown_timeout
            for worker in workers:
                remaining = max(0.0, deadline - monotonic())
                worker.join(remaining)

    def _worker(self) -> None:
        current_job_id: str | None = None
        try:
            while True:
                try:
                    item = self._queue.get(timeout=0.1)
                except Empty:
                    with self._lock:
                        if not self._accepting:
                            return
                    continue

                try:
                    job_id, operation, error_message = item
                    current_job_id = job_id
                    with self._lock:
                        record = self._jobs.get(job_id)
                        if record is None or record.status != "queued":
                            current_job_id = None
                            continue
                        if not self._accepting:
                            self._set_failed(
                                record,
                                "Job stopped because the application is shutting down.",
                            )
                            current_job_id = None
                            continue
                        record.status = "processing"
                        record.started_at = self._now()

                    try:
                        output_filename = operation()
                        if not isinstance(output_filename, str) or not output_filename:
                            raise RuntimeError("Job did not produce an output filename.")
                        output_filename = Path(output_filename).name
                    except Exception as error:
                        logger.error(
                            "event=background_job_failed job_id=%s error_type=%s",
                            job_id,
                            type(error).__name__,
                        )
                        with self._lock:
                            record = self._jobs.get(job_id)
                            if record is not None and record.status == "processing":
                                self._set_failed(record, error_message)
                    except BaseException:
                        # Preserve process-level signals while recording a terminal state.
                        with self._lock:
                            record = self._jobs.get(job_id)
                            if record is not None and record.status == "processing":
                                self._set_failed(record, "Job worker stopped unexpectedly.")
                        raise
                    else:
                        with self._lock:
                            record = self._jobs.get(job_id)
                            if record is not None and record.status == "processing":
                                record.status = "completed"
                                record.output_filename = output_filename
                                record.completed_at = self._now()
                    finally:
                        current_job_id = None
                finally:
                    self._queue.task_done()
        finally:
            with self._lock:
                if current_job_id is not None:
                    record = self._jobs.get(current_job_id)
                    if record is not None and record.status == "processing":
                        self._set_failed(record, "Job worker stopped unexpectedly.")
                self._live_workers -= 1
                if self._accepting and self._live_workers == 0:
                    self._accepting = False
                    self._reservations.clear()
                    self._fail_queued_locked("Job worker stopped unexpectedly.")

    def _fail_queued_locked(self, message: str) -> None:
        while True:
            try:
                item = self._queue.get_nowait()
            except Empty:
                break
            try:
                job_id, _, _ = item
                record = self._jobs.get(job_id)
                if record is not None and record.status == "queued":
                    self._set_failed(record, message)
            finally:
                self._queue.task_done()

    @staticmethod
    def _set_failed(record: _JobRecord, message: str) -> None:
        record.status = "failed"
        record.error = message
        record.completed_at = InProcessJobManager._now()

    def _prune_history(self) -> None:
        terminal = {"completed", "failed"}
        while len(self._jobs) >= self._max_history:
            oldest_terminal = next(
                (job_id for job_id, record in self._jobs.items() if record.status in terminal),
                None,
            )
            if oldest_terminal is None:
                break
            del self._jobs[oldest_terminal]

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()
