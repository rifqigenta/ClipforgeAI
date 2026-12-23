import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path

from app.services.project_store import ProjectStore
from app.services.project_worker import ProjectDownloadWorker


class ProjectWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = ProjectStore(self.root / "db.sqlite3")
        self.store.migrate()
        self.calls = []

    def tearDown(self):
        self.temp.cleanup()

    def add(self, video_id):
        return self.store.create_or_get(f"https://www.youtube.com/watch?v={video_id}", video_id, {"clip_count": 2})[0]

    def fake(self, url, directory):
        self.calls.append(url)
        path = Path(directory) / "fixture.mp4"
        path.write_bytes(b"valid fixture")
        return {"filename": path.name, "title": "Fixture", "duration_seconds": 5, "source_url": url}

    def wait_status(self, project_id, status):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            state = self.store.get_project(project_id)["stages"][0]["status"]
            if state == status:
                return
            time.sleep(.01)
        self.fail(f"stage did not reach {status}")

    def test_download_complete_metadata_dedupe_and_completed_not_repeated(self):
        project = self.add("abcdefghijk")
        worker = ProjectDownloadWorker(self.store, self.root / "media", self.fake, poll_seconds=.02)
        worker.start()
        worker.notify()
        self.wait_status(project["id"], "completed")
        worker.stop()
        reopened = ProjectStore(self.store.path)
        artifact = reopened.get_project(project["id"])["stages"][0]["output"]
        self.assertEqual(artifact["filename"], "fixture.mp4")
        self.assertEqual(artifact["size_bytes"], 13)
        self.assertEqual(len(self.calls), 1)
        worker2 = ProjectDownloadWorker(reopened, self.root / "media", self.fake, poll_seconds=.02)
        worker2.start()
        time.sleep(.08)
        worker2.stop()
        self.assertEqual(len(self.calls), 1)

    def test_restart_recovers_running_and_cleans_partial(self):
        project = self.add("lmnopqrstuv")
        self.store.claim_next()
        directory = self.root / "media" / "projects" / project["id"]
        directory.mkdir(parents=True)
        (directory / ".clipforge-youtube-interrupted").mkdir()
        (directory / ".clipforge-youtube-interrupted" / "partial").write_bytes(b"partial")
        reopened = ProjectStore(self.store.path)
        worker = ProjectDownloadWorker(reopened, self.root / "media", self.fake, poll_seconds=.02)
        worker.start()
        self.wait_status(project["id"], "completed")
        worker.stop()
        stage = reopened.get_project(project["id"])["stages"][0]
        self.assertEqual(stage["attempts"], 2)
        self.assertFalse((directory / ".clipforge-youtube-interrupted").exists())

    def test_worker_never_claims_future_stages_and_projects_are_sequential(self):
        first, second = self.add("abcdefghijk"), self.add("lmnopqrstuv")
        active = 0
        peak = 0
        lock = threading.Lock()
        def slow(url, directory):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(.04)
            result = self.fake(url, directory)
            with lock: active -= 1
            return result
        worker = ProjectDownloadWorker(self.store, self.root / "media", slow, poll_seconds=.01)
        worker.start()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and len(self.calls) < 2: time.sleep(.01)
        worker.stop()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(peak, 1)
        self.assertEqual(self.store.get_project(first["id"])["stages"][1]["status"], "queued")
        self.assertEqual(self.store.get_project(second["id"])["stages"][1]["status"], "queued")

    def test_download_failure_is_safe_and_retryable(self):
        project = self.add("abcdefghijk")
        failed = True
        def maybe_fail(url, directory):
            nonlocal failed
            if failed:
                failed = False
                raise RuntimeError("private path must not leak")
            return self.fake(url, directory)
        worker = ProjectDownloadWorker(self.store, self.root / "media", maybe_fail, poll_seconds=.02)
        worker.start(); worker.notify(); self.wait_status(project["id"], "failed")
        self.assertNotIn(str(self.root), self.store.get_project(project["id"])["stages"][0]["error"])
        self.store.retry_stage(project["id"], "download"); worker.notify(); self.wait_status(project["id"], "completed")
        worker.stop()

    def test_shutdown_does_not_mark_interrupted_work_completed(self):
        project = self.add("abcdefghijk")
        entered, release = threading.Event(), threading.Event()
        def blocking(url, directory):
            entered.set(); release.wait(2)
            return self.fake(url, directory)
        worker = ProjectDownloadWorker(self.store, self.root / "media", blocking, poll_seconds=.02)
        worker.start(); self.assertTrue(entered.wait(2))
        worker.stop(timeout=.02)
        release.set()
        time.sleep(.05)
        self.assertEqual(self.store.get_project(project["id"])["stages"][0]["status"], "running")

    def test_transcription_stage_publishes_versioned_json_atomically(self):
        project = self.add("abcdefghijk")
        claimed = self.store.claim_next()
        source_dir = self.root / "media" / "projects" / project["id"]
        source_dir.mkdir(parents=True)
        (source_dir / "fixture.mp4").write_bytes(b"synthetic-source")
        self.store.transition_stage(project["id"], "download", "completed", output={"filename": "fixture.mp4"})
        def extract(command, **kwargs):
            Path(command[-1]).write_bytes(b"wav")
        transcript = {"language": "id", "duration": 1.0, "segments": [{"start": 0, "end": 1, "text": "halo", "words": [{"start": 0, "end": 1, "word": "halo"}]}]}
        worker = ProjectDownloadWorker(self.store, self.root / "media", self.fake, transcriber=lambda audio: transcript, poll_seconds=.01)
        with patch("app.services.project_worker.subprocess.run", side_effect=extract):
            worker.start()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and self.store.get_project(project["id"])["stages"][1]["status"] != "completed": time.sleep(.01)
            worker.stop()
        stage = self.store.get_project(project["id"])["stages"][1]
        self.assertEqual(stage["status"], "completed")
        self.assertEqual(stage["output"]["filename"], "transcript.json")
        import json
        saved = json.loads((source_dir / "transcript.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["schema_version"], 1)
        self.assertEqual(saved["segments"][0]["words"][0]["word"], "halo")

    def test_analysis_persists_bounded_explainable_candidates(self):
        project = self.add("abcdefghijk")
        self.store.claim_next()
        self.store.transition_stage(project["id"], "download", "completed", output={"filename": "fixture.mp4"})
        self.store.claim_next()
        self.store.transition_stage(project["id"], "transcribe", "completed", output={"filename": "transcript.json"})
        directory = self.root / "media" / "projects" / project["id"]
        directory.mkdir(parents=True)
        segments = [{"start": i * 12, "end": i * 12 + 8, "text": (f"Apa yang terjadi berikutnya? Ini cerita dan penjelasan nomor {i} dengan informasi penting.")} for i in range(12)]
        import json
        (directory / "transcript.json").write_text(json.dumps({"duration": 150, "segments": segments}), encoding="utf-8")
        worker = ProjectDownloadWorker(self.store, self.root / "media", self.fake, transcriber=lambda _: {})
        worker.start()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and self.store.get_project(project["id"])["stages"][2]["status"] != "completed": time.sleep(.01)
        worker.stop()
        candidates = self.store.list_candidates(project["id"])
        self.assertLessEqual(len(candidates), 2)
        if candidates:
            self.assertIn("score_components", candidates[0])
            self.assertTrue(candidates[0]["reasons"])


if __name__ == "__main__":
    unittest.main()

