from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import math
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Lock, RLock, Thread
from time import monotonic
from typing import Callable
from uuid import uuid4


DEFAULT_WORKERS = 1
DEFAULT_QUEUE_CAPACITY = 2
DEFAULT_JOB_HISTORY = 1000
DEFAULT_SHUTDOWN_TIMEOUT_SECONDS = 10.0
JOB_STATES = {"queued", "processing", "completed", "failed", "cancelled"}
logger = logging.getLogger(__name__)


class JobQueueFull(Exception):
    pass


class JobManagerStopped(Exception):
    pass


class InvalidJobReservation(Exception):
    pass


class JobCancelled(Exception):
    """Raised by a controlled worker after it has stopped cancellable work."""


class JobControl:
    """Small, thread-safe control surface for jobs that support cancellation."""

    def __init__(self, manager: "InProcessJobManager", job_id: str, cancel_event: Event):
        self.job_id = job_id
        self.cancel_event = cancel_event
        self._manager = manager

    def set_stage(self, stage: str) -> bool:
        return self._manager._set_stage(self.job_id, stage)

    def begin_commit(self, stage: str = "registering_output") -> bool:
        return self._manager._begin_commit(self.job_id, stage)

    def raise_if_cancelled(self) -> None:
        if self.cancel_event.is_set():
            raise JobCancelled("Job was cancelled.")

    def report_progress(self, progress: float, stage: str) -> bool:
        return self._manager._report_progress(self.job_id, progress, stage)

    def update_result_metadata(self, metadata: dict) -> bool:
        return self._manager._update_result_metadata(self.job_id, metadata)


@dataclass
class _JobRecord:
    job_id: str
    status: str
    created_at: str
    started_at: str | None = None
    completed_at: str | None = None
    output_filename: str | None = None
    output_required: bool = True
    error: str | None = None
    result_metadata: dict | None = None
    stage: str | None = None
    progress: float | None = None
    cancellable: bool = False
    cancel_event: Event | None = None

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
        if self.stage is not None:
            result["stage"] = self.stage
        if self.progress is not None:
            result["progress"] = self.progress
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
                self._queue.put_nowait((job_id, operation, error_message, False))
            except Full as error:
                del self._jobs[job_id]
                raise JobQueueFull("Clip job queue is full.") from error
            return initial_status

    def submit_controlled_reserved(
        self,
        reservation: str,
        operation: Callable[[JobControl], str | None],
        error_message: str = "Job failed.",
        result_metadata: dict | None = None,
        output_required: bool = True,
    ) -> dict:
        """Submit a job that reports stages and cooperatively supports cancellation."""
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
                stage="queued",
                output_required=output_required,
                cancellable=True,
                cancel_event=Event(),
            )
            initial_status = record.snapshot()
            self._jobs[job_id] = record
            try:
                self._queue.put_nowait((job_id, operation, error_message, True))
            except Full as error:
                del self._jobs[job_id]
                raise JobQueueFull("Clip job queue is full.") from error
            return initial_status

    def cancel(self, job_id: str) -> str:
        """Return accepted, rejected, or not_found without changing terminal jobs."""
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                return "not_found"
            if record.status == "queued" and record.cancellable:
                record.status = "cancelled"
                record.stage = "cancelled"
                record.completed_at = self._now()
                record.cancellable = False
                if record.cancel_event is not None:
                    record.cancel_event.set()
                return "accepted"
            if record.status == "processing" and record.cancellable:
                if record.cancel_event is not None:
                    record.cancel_event.set()
                return "accepted"
            return "rejected"

    def _set_stage(self, job_id: str, stage: str) -> bool:
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None or record.status != "processing" or (record.cancel_event and record.cancel_event.is_set()):
                return False
            record.stage = stage
            return True

    def _begin_commit(self, job_id: str, stage: str) -> bool:
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None or record.status != "processing" or (record.cancel_event and record.cancel_event.is_set()):
                return False
            record.stage = stage
            record.cancellable = False
            return True

    def _report_progress(self, job_id: str, progress: float, stage: str) -> bool:
        if isinstance(progress, bool) or not isinstance(progress, (int, float)) or not math.isfinite(progress) or not 0 <= progress <= 100:
            raise ValueError("Job progress must be finite and between 0 and 100.")
        if not isinstance(stage, str) or not stage or len(stage) > 80:
            raise ValueError("Job stage must be a short non-empty string.")
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None or record.status != "processing" or (record.cancel_event and record.cancel_event.is_set()):
                return False
            record.progress = float(progress)
            record.stage = stage
            return True

    def _update_result_metadata(self, job_id: str, metadata: dict) -> bool:
        if not isinstance(metadata, dict):
            raise ValueError("Job metadata must be an object.")
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None or record.status != "processing":
                return False
            if record.result_metadata is None:
                record.result_metadata = {}
            record.result_metadata.update(deepcopy(metadata))
            return True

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
                for record in self._jobs.values():
                    if record.status == "processing" and record.cancellable and record.cancel_event is not None:
                        record.cancel_event.set()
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
                    job_id, operation, error_message, controlled = item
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
                        if controlled:
                            record.stage = "waiting_for_resources"

                    try:
                        if controlled:
                            record = self._jobs.get(job_id)
                            control = JobControl(self, job_id, record.cancel_event)
                            output_filename = operation(control)
                        else:
                            control = None
                            output_filename = operation()
                        with self._lock:
                            record = self._jobs.get(job_id)
                            output_required = record.output_required if record is not None else True
                        if output_required:
                            if not isinstance(output_filename, str) or not output_filename:
                                raise RuntimeError("Job did not produce an output filename.")
                            output_filename = Path(output_filename).name
                        elif output_filename is not None:
                            raise RuntimeError("Job unexpectedly produced an output filename.")
                    except Exception as error:
                        cancelled = isinstance(error, JobCancelled)
                        with self._lock:
                            current_record = self._jobs.get(job_id)
                            cancelled = cancelled or bool(
                                current_record and current_record.cancel_event and current_record.cancel_event.is_set()
                            )
                        logger.log(
                            logging.INFO if cancelled else logging.ERROR,
                            "event=%s job_id=%s error_type=%s",
                            "background_job_cancelled" if cancelled else "background_job_failed",
                            job_id,
                            type(error).__name__,
                        )
                        with self._lock:
                            record = self._jobs.get(job_id)
                            if record is not None and record.status == "processing":
                                if cancelled:
                                    self._set_cancelled(record)
                                else:
                                    self._set_failed(record, getattr(error, "public_message", error_message))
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
                                if record.cancel_event and record.cancel_event.is_set():
                                    self._set_cancelled(record)
                                else:
                                    record.status = "completed"
                                    record.output_filename = output_filename
                                    if record.stage is not None:
                                        record.stage = "completed"
                                    record.cancellable = False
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
                job_id, _, _, _ = item
                record = self._jobs.get(job_id)
                if record is not None and record.status == "queued":
                    self._set_failed(record, message)
            finally:
                self._queue.task_done()

    @staticmethod
    def _set_failed(record: _JobRecord, message: str) -> None:
        record.status = "failed"
        record.error = message
        record.output_filename = None
        record.cancellable = False
        if record.stage is not None:
            record.stage = "failed"
        record.completed_at = InProcessJobManager._now()

    @staticmethod
    def _set_cancelled(record: _JobRecord) -> None:
        record.status = "cancelled"
        record.error = None
        record.output_filename = None
        record.cancellable = False
        record.stage = "cancelled"
        record.completed_at = InProcessJobManager._now()

    def _prune_history(self) -> None:
        terminal = {"completed", "failed", "cancelled"}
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
