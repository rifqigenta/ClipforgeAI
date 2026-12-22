import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

import app.main as main
from app.services.job_manager import (
    InProcessJobManager,
    JobCancelled,
    JobManagerStopped,
    JobQueueFull,
)
from app.services.resource_limiter import MediaResourceLimiter


def wait_for_status(manager, job_id, expected, timeout=2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = manager.get(job_id)
        if job is not None and job["status"] in expected:
            return job
        time.sleep(0.005)
    raise AssertionError(f"Job {job_id} did not reach {expected}")


def mocked_clip_output(_input, output, *_args, **kwargs):
    Path(output).write_bytes(b"mock output")
    if "on_published" in kwargs:
        kwargs["on_published"](Path(output).stat())


class JobManagerTests(unittest.TestCase):
    def setUp(self):
        self.manager = InProcessJobManager()
        self.manager.start()

    def tearDown(self):
        self.manager.shutdown()

    def test_successful_job_has_timestamps_and_filename(self):
        submitted = self.manager.submit(lambda: r"C:\private\clips\finished.mp4")

        self.assertEqual(submitted["status"], "queued")
        self.assertNotIn("output_filename", submitted)
        self.assertTrue(submitted["job_id"])

        completed = wait_for_status(self.manager, submitted["job_id"], {"completed"})
        self.assertIsNotNone(completed["created_at"])
        self.assertIsNotNone(completed["started_at"])
        self.assertIsNotNone(completed["completed_at"])
        self.assertEqual(completed["output_filename"], "finished.mp4")
        self.assertNotIn("stage", completed)
        self.assertNotIn("private", str(completed))
        self.assertNotIn("error", completed)

    def test_optional_job_result_metadata_is_preserved_in_snapshots(self):
        metadata = {"kind": "vertical_render", "size": {"width": 720}}
        reservation = self.manager.reserve()
        submitted = self.manager.submit_reserved(
            reservation,
            lambda: "render.mp4",
            result_metadata=metadata,
        )
        submitted["metadata"]["size"]["width"] = 1
        completed = wait_for_status(self.manager, submitted["job_id"], {"completed"})
        self.assertEqual(completed["metadata"], metadata)

    def test_failed_job_uses_sanitized_error(self):
        def fail():
            raise RuntimeError(r"C:\private\input.mp4: internal ffmpeg details")

        submitted = self.manager.submit(fail)
        failed = wait_for_status(self.manager, submitted["job_id"], {"failed"})

        self.assertEqual(failed["error"], "Job failed.")
        self.assertNotIn("private", str(failed))
        self.assertNotIn("output_filename", failed)
        self.assertNotIn("stage", failed)
        self.assertIsNotNone(failed["started_at"])

    def test_failed_job_log_records_event_without_exception_details(self):
        private_path = r"C:\private\input.mp4"

        def fail():
            raise RuntimeError(f"failed while processing {private_path}")

        with self.assertLogs("app.services.job_manager", level="ERROR") as captured:
            submitted = self.manager.submit(fail)
            failed = wait_for_status(self.manager, submitted["job_id"], {"failed"})

        self.assertEqual(failed["error"], "Job failed.")
        log_text = "\n".join(captured.output)
        self.assertIn("event=background_job_failed", log_text)
        self.assertIn("error_type=RuntimeError", log_text)
        self.assertNotIn(private_path, log_text)
        self.assertIsNotNone(failed["completed_at"])

    def test_unknown_job_returns_none(self):
        self.assertIsNone(self.manager.get("unknown-job-id"))

    def test_queue_capacity_rejects_excess_jobs(self):
        manager = InProcessJobManager(max_workers=1, queue_capacity=1)
        manager.start()
        active_started = threading.Event()
        release_active = threading.Event()

        def wait_for_release():
            active_started.set()
            release_active.wait(2)
            return "active.mp4"

        try:
            active = manager.submit(wait_for_release)
            self.assertTrue(active_started.wait(1))
            queued = manager.submit(lambda: "queued.mp4")
            with self.assertRaises(JobQueueFull):
                manager.submit(lambda: "rejected.mp4")
            release_active.set()
            self.assertEqual(
                wait_for_status(manager, active["job_id"], {"completed"})["status"],
                "completed",
            )
            self.assertEqual(
                wait_for_status(manager, queued["job_id"], {"completed"})["status"],
                "completed",
            )
        finally:
            release_active.set()
            manager.shutdown()

    def test_status_snapshots_remain_consistent_during_concurrent_reads(self):
        processing = threading.Event()
        release = threading.Event()
        submitted = self.manager.submit(
            lambda: (processing.set(), release.wait(2), "thread-safe.mp4")[-1]
        )
        self.assertTrue(processing.wait(1))
        observed = []

        def read_statuses():
            for _ in range(100):
                observed.append(self.manager.get(submitted["job_id"]))

        readers = [threading.Thread(target=read_statuses) for _ in range(4)]
        for reader in readers:
            reader.start()
        release.set()
        for reader in readers:
            reader.join(1)

        completed = wait_for_status(self.manager, submitted["job_id"], {"completed"})
        observed.append(completed)
        for status in observed:
            self.assertIn(status["status"], {"queued", "processing", "completed", "failed"})
            if status["status"] == "queued":
                self.assertIsNone(status["started_at"])
                self.assertNotIn("output_filename", status)
            if status["status"] == "completed":
                self.assertIsNotNone(status["started_at"])
                self.assertIsNotNone(status["completed_at"])
                self.assertIn("output_filename", status)

    def test_shutdown_fails_queued_jobs_and_waits_for_active_job(self):
        active_started = threading.Event()
        release_active = threading.Event()
        active = self.manager.submit(
            lambda: (active_started.set(), release_active.wait(2), "active.mp4")[-1]
        )
        self.assertTrue(active_started.wait(1))
        queued = self.manager.submit(lambda: "queued.mp4")

        shutdown_thread = threading.Thread(target=self.manager.shutdown)
        shutdown_thread.start()
        queued_status = wait_for_status(self.manager, queued["job_id"], {"failed"})
        self.assertEqual(queued_status["error"], "Job stopped because the application is shutting down.")
        with self.assertRaises(JobManagerStopped):
            self.manager.submit(lambda: "late.mp4")

        release_active.set()
        shutdown_thread.join(2)
        self.assertFalse(shutdown_thread.is_alive())
        self.assertEqual(self.manager.get(active["job_id"])["status"], "completed")

    def test_shutdown_is_bounded_and_keeps_active_job_processing(self):
        manager = InProcessJobManager(shutdown_timeout=0.05)
        manager.start()
        started = threading.Event()
        release = threading.Event()
        submitted = manager.submit(
            lambda: (started.set(), release.wait(), "slow.mp4")[-1]
        )
        self.assertTrue(started.wait(1))

        began = time.monotonic()
        manager.shutdown()
        elapsed = time.monotonic() - began
        self.assertLess(elapsed, 0.5)
        self.assertEqual(manager.get(submitted["job_id"])["status"], "processing")
        with self.assertRaises(JobManagerStopped):
            manager.submit(lambda: "late.mp4")

        # A repeated shutdown is safe and remains bounded while the task is active.
        began = time.monotonic()
        manager.shutdown()
        self.assertLess(time.monotonic() - began, 0.5)
        self.assertEqual(manager.get(submitted["job_id"])["status"], "processing")

        release.set()
        completed = wait_for_status(manager, submitted["job_id"], {"completed"})
        self.assertEqual(completed["output_filename"], "slow.mp4")
        manager.shutdown()

    def test_concurrent_admission_never_exceeds_total_capacity(self):
        manager = InProcessJobManager(max_workers=1, queue_capacity=2)
        manager.start()
        barrier = threading.Barrier(12)
        accepted = []
        rejected = []
        results_lock = threading.Lock()

        def reserve_slot():
            barrier.wait()
            try:
                result = manager.reserve()
                with results_lock:
                    accepted.append(result)
            except JobQueueFull:
                with results_lock:
                    rejected.append(True)

        threads = [threading.Thread(target=reserve_slot) for _ in range(12)]
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(2)
                self.assertFalse(thread.is_alive())
            self.assertEqual(len(accepted), 3)
            self.assertEqual(len(rejected), 9)
        finally:
            for reservation in accepted:
                manager.release(reservation)
            manager.shutdown()

    def test_shutdown_rejects_an_unsubmitted_reservation(self):
        manager = InProcessJobManager(shutdown_timeout=0)
        manager.start()
        reservation = manager.reserve()
        manager.shutdown()
        with self.assertRaises(JobManagerStopped):
            manager.submit_reserved(reservation, lambda: "late.mp4")

    def test_process_level_task_failure_does_not_strand_jobs(self):
        class WorkerSignal(BaseException):
            pass

        manager = InProcessJobManager(max_workers=1, queue_capacity=1)
        manager.start()
        started = threading.Event()
        release = threading.Event()

        def signal_worker():
            started.set()
            release.wait(2)
            raise WorkerSignal()

        with patch("threading.excepthook") as exception_hook:
            failed_active = manager.submit(signal_worker)
            self.assertTrue(started.wait(1))
            failed_queued = manager.submit(lambda: "never-run.mp4")
            release.set()
            active_status = wait_for_status(manager, failed_active["job_id"], {"failed"})
            queued_status = wait_for_status(manager, failed_queued["job_id"], {"failed"})

        self.assertEqual(active_status["error"], "Job worker stopped unexpectedly.")
        self.assertEqual(queued_status["error"], "Job worker stopped unexpectedly.")
        exception_hook.assert_called_once()
        with self.assertRaises(JobManagerStopped):
            manager.submit(lambda: "after-worker-exit.mp4")
        manager.shutdown()

    def test_controlled_job_can_be_cancelled_while_waiting_without_running_worker_body(self):
        started = threading.Event()
        release = threading.Event()

        blocker = self.manager.submit(lambda: (started.set(), release.wait(2), "blocker.mp4")[-1])
        self.assertTrue(started.wait(1))
        ran = threading.Event()
        reservation = self.manager.reserve()
        queued = self.manager.submit_controlled_reserved(
            reservation,
            lambda control: (ran.set(), "unexpected.mp4")[-1],
        )
        self.assertEqual(self.manager.cancel(queued["job_id"]), "accepted")
        self.assertEqual(self.manager.get(queued["job_id"])["status"], "cancelled")
        release.set()
        wait_for_status(self.manager, blocker["job_id"], {"completed"})
        time.sleep(0.03)
        self.assertFalse(ran.is_set())

    def test_controlled_job_cancellation_is_terminal_and_stage_updates_cannot_overwrite_it(self):
        started = threading.Event()
        finished = threading.Event()

        def operation(control):
            started.set()
            control.cancel_event.wait(1)
            finished.set()
            control.raise_if_cancelled()
            return "late.mp4"

        reservation = self.manager.reserve()
        submitted = self.manager.submit_controlled_reserved(reservation, operation)
        self.assertTrue(started.wait(1))
        self.assertEqual(self.manager.cancel(submitted["job_id"]), "accepted")
        cancelled = wait_for_status(self.manager, submitted["job_id"], {"cancelled"})
        self.assertEqual(cancelled["stage"], "cancelled")
        self.assertNotIn("output_filename", cancelled)
        self.assertTrue(finished.is_set())
        self.assertEqual(self.manager.cancel(submitted["job_id"]), "rejected")

    def test_controlled_job_commit_rejects_late_cancellation(self):
        committing = threading.Event()
        finish = threading.Event()

        def operation(control):
            self.assertTrue(control.begin_commit())
            committing.set()
            finish.wait(1)
            return "committed.mp4"

        reservation = self.manager.reserve()
        submitted = self.manager.submit_controlled_reserved(reservation, operation)
        self.assertTrue(committing.wait(1))
        self.assertEqual(self.manager.cancel(submitted["job_id"]), "rejected")
        finish.set()
        completed = wait_for_status(self.manager, submitted["job_id"], {"completed"})
        self.assertEqual(completed["output_filename"], "committed.mp4")

    def test_shutdown_signals_active_controlled_job(self):
        started = threading.Event()

        def operation(control):
            started.set()
            control.cancel_event.wait(1)
            control.raise_if_cancelled()
            return "unexpected.mp4"

        reservation = self.manager.reserve()
        submitted = self.manager.submit_controlled_reserved(reservation, operation)
        self.assertTrue(started.wait(1))
        self.manager.shutdown()
        self.assertEqual(self.manager.get(submitted["job_id"])["status"], "cancelled")


class MediaResourceLimiterTests(unittest.TestCase):
    def test_active_operation_diagnostics_clear_after_success_and_exception(self):
        limiter = MediaResourceLimiter(max_concurrent=1)
        with limiter.acquire("clip_job_render"):
            active = limiter.active_operations()
            self.assertEqual([operation for operation, _ in active], ["clip_job_render"])
            self.assertGreaterEqual(active[0][1], 0)
            with limiter.try_acquire("transcription") as acquired:
                self.assertFalse(acquired)
        self.assertEqual(limiter.active_operations(), ())

        with self.assertRaises(RuntimeError):
            with limiter.try_acquire("transcription") as acquired:
                self.assertTrue(acquired)
                raise RuntimeError("synthetic failure")
        self.assertEqual(limiter.active_operations(), ())
        with limiter.try_acquire("transcription") as acquired:
            self.assertTrue(acquired)

    def test_cancellable_permit_is_untracked_and_released_when_cancelled_during_work(self):
        limiter = MediaResourceLimiter(max_concurrent=1)
        cancel = threading.Event()
        with self.assertRaises(RuntimeError):
            with limiter.acquire_cancellable(cancel, operation="editing_render"):
                self.assertEqual(limiter.active_operations()[0][0], "editing_render")
                cancel.set()
                raise RuntimeError("worker stopped after cancellation")
        self.assertEqual(limiter.active_operations(), ())
        with limiter.try_acquire("transcription") as acquired:
            self.assertTrue(acquired)

    def test_permit_is_released_when_operation_raises(self):
        limiter = MediaResourceLimiter(max_concurrent=1)
        with self.assertRaises(RuntimeError):
            with limiter.acquire():
                raise RuntimeError("mock failure")

        acquired = threading.Event()

        def acquire_after_failure():
            with limiter.acquire():
                acquired.set()

        thread = threading.Thread(target=acquire_after_failure)
        thread.start()
        self.assertTrue(acquired.wait(1))
        thread.join(1)
        self.assertFalse(thread.is_alive())

    def test_cancellable_wait_releases_without_acquiring_after_cancellation(self):
        limiter = MediaResourceLimiter(max_concurrent=1)
        cancel = threading.Event()
        entered = threading.Event()

        def wait_for_permit():
            try:
                with limiter.acquire_cancellable(cancel, poll_interval=0.01):
                    entered.set()
            except Exception:
                pass

        with limiter.acquire():
            worker = threading.Thread(target=wait_for_permit)
            worker.start()
            time.sleep(0.03)
            cancel.set()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertFalse(entered.is_set())
        with limiter.try_acquire() as acquired:
            self.assertTrue(acquired)


class SharedMediaRouteLimiterTests(unittest.TestCase):
    def setUp(self):
        self.request = main.ClipRequest(input_path="input.mp4", start=1, duration=2)
        self.transcribe_request = main.TranscribeRequest(input_path="input.mp4")
        self.manager = InProcessJobManager()
        self.manager.start()
        self.previous_manager = getattr(main.app.state, "clip_job_manager", None)
        main.app.state.clip_job_manager = self.manager

    def tearDown(self):
        self.manager.shutdown()
        main.app.state.clip_job_manager = self.previous_manager

    def assert_shared_permit_available(self):
        with main.media_resource_limiter.try_acquire() as acquired:
            self.assertTrue(acquired)

    def test_sync_clip_returns_429_when_shared_permit_is_busy(self):
        with main.media_resource_limiter.acquire():
            with patch("app.main._validate_clip_request") as validate:
                with self.assertRaises(HTTPException) as raised:
                    main.video_clip(self.request)

        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(raised.exception.detail, main.MEDIA_BUSY_MESSAGE)
        validate.assert_not_called()

    def test_transcription_queues_behind_an_occupied_shared_permit(self):
        with patch("app.main._resolve_input", return_value=Path("safe.wav")):
            with patch("app.main.transcribe_audio", return_value={"language": "en", "duration": 1, "segments": []}) as transcribe:
                with main.media_resource_limiter.acquire("clip_job_render"):
                    submitted = main.video_transcribe(self.transcribe_request)
                    self.assertEqual(submitted["status"], "queued")
                    transcribe.assert_not_called()
                completed = wait_for_status(self.manager, submitted["job_id"], {"completed"})
        self.assertEqual(completed["status"], "completed")
        transcribe.assert_called_once()
        self.assert_shared_permit_available()

    def test_sync_clip_releases_shared_permit_after_success_and_failures(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("app.main._validate_clip_request", return_value=(Path("safe.mp4"), 10.0)):
                with patch.object(main, "CLIPS_DIR", Path(temp_dir)):
                    with patch(
                        "app.main.create_clip",
                        side_effect=mocked_clip_output,
                    ):
                        result = main.video_clip(self.request)
                    self.assertEqual(Path(result["output"]).name, result["output"])
                    self.assert_shared_permit_available()

                    with patch(
                        "app.main.create_clip",
                        side_effect=RuntimeError("mock render failure"),
                    ):
                        with self.assertRaises(HTTPException) as raised:
                            main.video_clip(self.request)
                    self.assertEqual(raised.exception.status_code, 500)
                    self.assert_shared_permit_available()

        with patch(
            "app.main._validate_clip_request",
            side_effect=HTTPException(422, "invalid interval"),
        ):
            with self.assertRaises(HTTPException):
                main.video_clip(self.request)
        self.assert_shared_permit_available()

    def test_transcription_releases_shared_permit_after_success_and_failure(self):
        with patch("app.main._resolve_input", return_value=Path("safe.wav")):
            for outcome, expected in [
                ({"language": "en", "duration": 1, "segments": []}, "completed"),
                (RuntimeError("mock failure"), "failed"),
                (TimeoutError("mock timeout"), "failed"),
            ]:
                transcribe_patch = (
                    patch("app.main.transcribe_audio", return_value=outcome)
                    if isinstance(outcome, dict)
                    else patch("app.main.transcribe_audio", side_effect=outcome)
                )
                with transcribe_patch:
                    submitted = main.video_transcribe(self.transcribe_request)
                    terminal = wait_for_status(self.manager, submitted["job_id"], {expected})
                    self.assertEqual(terminal["status"], expected)
                    self.assert_shared_permit_available()

    def test_background_clip_holds_the_same_permit_as_sync_routes(self):
        entered_render = threading.Event()
        release_render = threading.Event()

        def mocked_render(_input, output, *_args, **kwargs):
            entered_render.set()
            release_render.wait(2)
            Path(output).write_bytes(b"mock output")
            if "on_published" in kwargs:
                kwargs["on_published"](Path(output).stat())

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("app.main._validate_clip_request", return_value=(Path("safe.mp4"), 10.0)):
                with patch.object(main, "CLIPS_DIR", Path(temp_dir)):
                    with patch("app.main.create_clip", side_effect=mocked_render):
                        with patch("app.main._resolve_input", return_value=Path("safe.wav")):
                            with patch("app.main.transcribe_audio", return_value={"language": "en", "duration": 1, "segments": []}) as transcribe:
                                submitted = main.submit_clip_job(self.request)
                                self.assertTrue(entered_render.wait(1))

                                with patch("app.main._validate_clip_request") as validate:
                                    with self.assertRaises(HTTPException) as raised:
                                        main.video_clip(self.request)
                                self.assertEqual(raised.exception.status_code, 429)
                                validate.assert_not_called()

                                transcription = main.video_transcribe(self.transcribe_request)
                                self.assertEqual(transcription["status"], "queued")
                                transcribe.assert_not_called()
                                release_render.set()
                                completed = wait_for_status(self.manager, submitted["job_id"], {"completed"})
                                transcribed = wait_for_status(self.manager, transcription["job_id"], {"completed"})

        self.assertEqual(completed["status"], "completed")
        self.assertEqual(transcribed["status"], "completed")
        self.assert_shared_permit_available()

    def test_background_failure_releases_shared_permit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("app.main._validate_clip_request", return_value=(Path("safe.mp4"), 10.0)):
                with patch.object(main, "CLIPS_DIR", Path(temp_dir)):
                    with patch(
                        "app.main.create_clip",
                        side_effect=RuntimeError("mock render failure"),
                    ):
                        submitted = main.submit_clip_job(self.request)
                        failed = wait_for_status(self.manager, submitted["job_id"], {"failed"})

        self.assertEqual(failed["error"], "Video clip processing failed.")
        self.assert_shared_permit_available()


class ClipJobAPITests(unittest.TestCase):
    def setUp(self):
        self.manager = InProcessJobManager()
        self.manager.start()
        self.previous_manager = getattr(main.app.state, "clip_job_manager", None)
        main.app.state.clip_job_manager = self.manager
        self.request = main.ClipRequest(input_path="input.mp4", start=1, duration=2)

    def tearDown(self):
        self.manager.shutdown()
        main.app.state.clip_job_manager = self.previous_manager

    def test_submit_returns_202_queued_then_status_completes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("app.main._validate_clip_request", return_value=(Path("safe.mp4"), 10.0)) as validate:
                with patch.object(main, "CLIPS_DIR", Path(temp_dir)):
                    with patch(
                        "app.main.create_clip",
                        side_effect=mocked_clip_output,
                    ):
                        submitted = main.submit_clip_job(self.request)
                        self.assertEqual(submitted["status"], "queued")
                        self.assertNotIn("output_filename", submitted)
                        completed = wait_for_status(
                            self.manager, submitted["job_id"], {"completed"}
                        )

        route = next(route for route in main.app.routes if getattr(route, "path", None) == "/jobs/clips")
        self.assertEqual(route.status_code, 202)
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(Path(completed["output_filename"]).name, completed["output_filename"])
        self.assertGreaterEqual(validate.call_count, 2)

    def test_failed_clip_job_has_sanitized_error(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch("app.main._validate_clip_request", return_value=(Path("safe.mp4"), 10.0)):
                with patch.object(main, "CLIPS_DIR", Path(temp_dir)):
                    with patch(
                        "app.main.create_clip",
                        side_effect=RuntimeError(r"C:\private\input.mp4 ffmpeg failure"),
                    ):
                        submitted = main.submit_clip_job(self.request)
                        failed = wait_for_status(
                            self.manager, submitted["job_id"], {"failed"}
                        )

        self.assertEqual(failed["error"], "Video clip processing failed.")
        self.assertNotIn("private", str(failed))

    def test_unknown_job_endpoint_returns_404(self):
        with self.assertRaises(HTTPException) as raised:
            main.get_clip_job("unknown-job-id")
        self.assertEqual(raised.exception.status_code, 404)

    def test_full_queue_maps_to_429(self):
        manager = InProcessJobManager(max_workers=1, queue_capacity=1)
        manager.start()
        main.app.state.clip_job_manager = manager
        active_started = threading.Event()
        release_active = threading.Event()
        manager.submit(lambda: (active_started.set(), release_active.wait(2), "active.mp4")[-1])
        self.assertTrue(active_started.wait(1))
        manager.submit(lambda: "queued.mp4")

        try:
            with patch("app.main._validate_clip_request", return_value=(Path("safe.mp4"), 10.0)):
                with self.assertRaises(HTTPException) as raised:
                    main.submit_clip_job(self.request)
            self.assertEqual(raised.exception.status_code, 429)
        finally:
            release_active.set()
            manager.shutdown()
            main.app.state.clip_job_manager = self.manager

    def test_rejected_submission_does_not_probe_media(self):
        reservations = [self.manager.reserve() for _ in range(3)]
        try:
            with patch("app.main._validate_clip_request") as validate:
                with self.assertRaises(HTTPException) as raised:
                    main.submit_clip_job(self.request)
            self.assertEqual(raised.exception.status_code, 429)
            validate.assert_not_called()
        finally:
            for reservation in reservations:
                self.manager.release(reservation)

    def test_validation_failure_releases_admission_reservation(self):
        with patch(
            "app.main._validate_clip_request",
            side_effect=HTTPException(422, "invalid clip"),
        ):
            with self.assertRaises(HTTPException):
                main.submit_clip_job(self.request)

        reservation = self.manager.reserve()
        self.manager.release(reservation)
