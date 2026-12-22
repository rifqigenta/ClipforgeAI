import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.main as main
from app.services.job_manager import InProcessJobManager
from app.services.transcription_result_store import TranscriptionResultStore


TRANSCRIPT = {
    "language": "id",
    "duration": 8.25,
    "segments": [{
        "start": 0.2,
        "end": 1.7,
        "text": "Contoh ucapan.",
        "words": [{"start": 0.2, "end": 0.7, "word": "Contoh"}],
    }],
}


class TranscriptionJobAPITests(unittest.TestCase):
    def setUp(self):
        self.manager = InProcessJobManager()
        self.manager.start()
        self.client = TestClient(main.app)
        self.manager_patch = patch("app.main._get_job_manager", return_value=self.manager)
        self.resolve_patch = patch("app.main._resolve_input", return_value=Path("safe-source.mp4"))
        self.manager_patch.start()
        self.resolve_patch.start()

    def tearDown(self):
        self.resolve_patch.stop()
        self.manager_patch.stop()
        self.manager.shutdown()
        self.client.close()

    def wait_for(self, path, expected, timeout=2):
        deadline = time.monotonic() + timeout
        last_response = None
        while time.monotonic() < deadline:
            last_response = self.client.get(path)
            if last_response.status_code == 200 and last_response.json()["status"] in expected:
                return last_response.json()
            time.sleep(0.01)
        self.fail(f"Transcription job did not reach {expected}: {last_response}")

    def test_submit_returns_before_whisper_finishes_then_status_and_result_are_retrievable(self):
        entered = threading.Event()
        release = threading.Event()

        def slow_transcribe(*_args, **_kwargs):
            entered.set()
            release.wait(2)
            return TRANSCRIPT

        with patch("app.main.transcribe_audio", side_effect=slow_transcribe) as transcribe:
            response = self.client.post("/video/transcribe", json={"input_path": "source.mp4"})
            self.assertEqual(response.status_code, 202, response.text)
            self.assertEqual(response.json()["status"], "queued")
            self.assertTrue(entered.wait(1))
            status_url = f"/video/transcribe/{response.json()['job_id']}"
            running = self.client.get(status_url)
            self.assertEqual(running.status_code, 200)
            self.assertEqual(running.json()["status"], "running")
            self.assertEqual(self.client.get(status_url + "/result").status_code, 409)
            transcribe.assert_called_once_with("safe-source.mp4", hotwords=None)
            release.set()
            completed = self.wait_for(status_url, {"completed"})

        self.assertIn("completed_at", completed)
        result = self.client.get(status_url + "/result")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), TRANSCRIPT)
        with main.media_resource_limiter.try_acquire("transcription_test") as acquired:
            self.assertTrue(acquired)

    def test_failed_job_has_safe_status_and_no_result(self):
        with patch("app.main.transcribe_audio", side_effect=RuntimeError("private model detail")):
            submitted = self.client.post("/video/transcribe", json={"input_path": "source.mp4"})
            self.assertEqual(submitted.status_code, 202)
            status_url = f"/video/transcribe/{submitted.json()['job_id']}"
            failed = self.wait_for(status_url, {"failed"})

        self.assertEqual(failed["error"], "Transcription failed.")
        result = self.client.get(status_url + "/result")
        self.assertEqual(result.status_code, 409)
        with main.media_resource_limiter.try_acquire("transcription_test") as acquired:
            self.assertTrue(acquired)

    def test_cancel_while_waiting_for_permit_releases_the_waiter_and_reports_cancelled(self):
        with main.media_resource_limiter.acquire("render_test"):
            submitted = self.client.post("/video/transcribe", json={"input_path": "source.mp4"})
            self.assertEqual(submitted.status_code, 202)
            job_id = submitted.json()["job_id"]
            status_url = f"/video/transcribe/{job_id}"
            self.wait_for(status_url, {"running"})
            response = self.client.post(status_url + "/cancel")
            self.assertEqual(response.status_code, 200)
            self.wait_for(status_url, {"cancelled"})
        with main.media_resource_limiter.try_acquire("transcription_test") as acquired:
            self.assertTrue(acquired)

    def test_unknown_job_and_non_transcription_job_are_not_exposed(self):
        self.assertEqual(self.client.get("/video/transcribe/not-a-job").status_code, 404)
        reservation = self.manager.reserve()
        job = self.manager.submit_reserved(reservation, lambda: "clip.mp4")
        response = self.client.get(f"/video/transcribe/{job['job_id']}")
        self.assertEqual(response.status_code, 404)


class TranscriptionResultStoreTests(unittest.TestCase):
    def test_result_store_is_bounded_and_retrieves_recent_transcript(self):
        store = TranscriptionResultStore(max_results=2)
        store.put("one", {"language": "id", "duration": 1, "segments": []})
        store.put("two", {"language": "en", "duration": 2, "segments": []})
        store.put("three", TRANSCRIPT)
        self.assertIsNone(store.get("one"))
        self.assertEqual(store.get("three"), TRANSCRIPT)
        store.delete("three")
        self.assertIsNone(store.get("three"))


if __name__ == "__main__":
    unittest.main()
