import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.main as main
from app.services.project_store import ProjectStore
from app.services.project_worker import ProjectDownloadWorker
from app.services.subtitle_service import prepare_subtitles, render_ass, SubtitleTemplateSettings


class PersistentRenderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / "db.sqlite3"
        self.storage = self.root / "media"
        self.env = patch.dict(os.environ, {"CLIPFORGE_PROJECT_DB": str(self.db), "CLIPFORGE_PROJECT_WORKER_ENABLED": "0", "CLIPFORGE_RENDER_PRESET": "veryfast"})
        self.env.start()
        self.client = TestClient(main.app)
        self.client.__enter__()
        self.store = main.app.state.project_store
        self.project = self.store.create_project("https://youtube.com/watch?v=abcdefghijk", "abcdefghijk", {"clip_count": 1})

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.env.stop()
        self.temp.cleanup()

    def ready_project(self, selected=True):
        for stage in ("download", "transcribe", "analyze"):
            claim = self.store.claim_next((stage,))
            self.assertIsNotNone(claim)
            if stage == "download":
                directory = self.storage / "projects" / self.project["id"]
                directory.mkdir(parents=True)
                source = directory / "source.mp4"
                subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=12:duration=6", "-f", "lavfi", "-i", "sine=frequency=440:duration=6", "-shortest", "-c:v", "mpeg4", "-c:a", "aac", str(source)], check=True, timeout=30, capture_output=True)
                self.store.transition_stage(self.project["id"], stage, "completed", output={"filename": source.name})
            elif stage == "transcribe":
                words = [{"start": i * .45 + .1, "end": i * .45 + .4, "word": word} for i, word in enumerate(("This", "is", "a", "synthetic", "render", "caption", "timing", "test"))]
                transcript = {"duration": 6, "language": "en", "segments": [{"start": .1, "end": 3.8, "text": "This is a synthetic render caption timing test", "words": words}]}
                (self.storage / "projects" / self.project["id"] / "transcript.json").write_text(json.dumps(transcript), encoding="utf-8")
                self.store.transition_stage(self.project["id"], stage, "completed", output={"filename": "transcript.json"})
            else:
                self.store.save_candidates(self.project["id"], [{"id": "candidate-1", "start": 0, "end": 5, "score": 80, "transcript": "synthetic"}])
                self.store.transition_stage(self.project["id"], stage, "completed")
        self.store.select_candidates(self.project["id"], ["candidate-1"] if selected else [])

    def wait_render(self, render_id, status="completed"):
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            item = self.store.get_render(render_id)
            if item and item["status"] == status:
                return item
            time.sleep(.05)
        self.fail(f"render did not reach {status}; current={self.store.get_render(render_id)}")

    def test_render_waits_for_selection_and_api_validates(self):
        self.ready_project(selected=False)
        self.assertIsNone(self.store.claim_next(("render",)))
        url = f"/projects/{self.project['id']}/renders"
        self.assertEqual(self.client.post(url, json={"candidate_id": "candidate-1", "template": "podcast_bold"}).status_code, 409)
        self.store.select_candidates(self.project["id"], ["candidate-1"])
        self.assertEqual(self.client.post(url, json={"candidate_id": "missing", "template": "podcast_bold"}).status_code, 404)
        response = self.client.post(url, json={"candidate_id": "candidate-1", "template": "unknown"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["detail"]["code"], "unknown_template")

    def test_caption_ass_uses_word_timing(self):
        transcript = {"duration": 3, "segments": [{"start": 0, "end": 2, "text": "Hello there friend", "words": [{"start": 0, "end": .4, "word": "Hello"}, {"start": .5, "end": .9, "word": "there"}, {"start": 1, "end": 1.4, "word": "friend"}]}]}
        document = prepare_subtitles(transcript, clip_start=0, clip_end=2)
        ass = render_ass(document, "highlight", SubtitleTemplateSettings())
        self.assertEqual(len(document.cues), 1)
        self.assertEqual(len(document.cues[0].words), 3)
        self.assertIn("Dialogue: 0,0:00:00.00,0:00:00.50", ass)
        self.assertIn("\\c&H00FFD700&", ass)

    def test_synthetic_render_ffprobe_stream_download_and_dedup(self):
        self.ready_project()
        worker = ProjectDownloadWorker(self.store, self.storage, lambda *_: {}, transcriber=lambda _: {})
        main.app.state.project_worker = worker
        create = self.client.post(f"/projects/{self.project['id']}/renders", json={"candidate_id": "candidate-1", "template": "podcast_bold"})
        self.assertEqual(create.status_code, 202)
        render_id = create.json()["id"]
        worker.start()
        item = self.wait_render(render_id)
        worker.stop()
        # Simulate process death after MP4 publication but before SQLite completion.
        with self.store._connection() as db:
            db.execute("UPDATE stages SET status='running' WHERE project_id=? AND name='render'", (self.project["id"],))
            db.execute("UPDATE render_requests SET status='running' WHERE id=?", (render_id,))
        partial = self.storage / "projects" / self.project["id"] / f".{render_id}.old.partial.mp4"
        partial.write_bytes(b"interrupted render bytes")
        recovery = ProjectDownloadWorker(self.store, self.storage, lambda *_: {}, transcriber=lambda _: {})
        recovery.start()
        item = self.wait_render(render_id)
        recovery.stop()
        self.assertFalse(partial.exists())
        metadata = item["metadata"]
        video = self.storage / metadata["video_ref"]
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height", "-of", "json", str(video)], check=True, capture_output=True, text=True, timeout=15)
        streams = json.loads(probe.stdout)["streams"]
        self.assertTrue(any(s.get("codec_type") == "video" and s["width"] == 720 and s["height"] == 1280 for s in streams))
        self.assertTrue(any(s.get("codec_type") == "audio" for s in streams))
        self.assertGreater(video.stat().st_size, 0)
        self.assertTrue((self.storage / metadata["cover_ref"]).is_file())
        self.assertIn("Dialogue:", (self.storage / metadata["ass_ref"]).read_text(encoding="utf-8"))
        self.assertEqual(metadata["preset"], "veryfast")
        print(f"SYNTH_RENDER elapsed_seconds={metadata['elapsed_seconds']} size_bytes={metadata['size_bytes']} preset={metadata['preset']}")
        listing = self.client.get(f"/projects/{self.project['id']}/renders")
        self.assertEqual(listing.status_code, 200)
        self.assertNotIn(str(self.root), listing.text)
        self.assertEqual(self.client.get(listing.json()["items"][0]["stream_url"]).status_code, 200)
        self.assertEqual(self.client.get(listing.json()["items"][0]["download_url"]).status_code, 200)
        repeated = self.client.post(f"/projects/{self.project['id']}/renders", json={"candidate_id": "candidate-1", "template": "podcast_bold"})
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(repeated.json()["id"], render_id)
        self.assertEqual(self.store.get_project(self.project["id"])["stages"][-3]["attempts"], 2)
        with self.store._connection() as db:
            db.execute("INSERT INTO candidates(id,project_id,start_seconds,end_seconds,score,data_json) VALUES(?,?,?,?,?,?)", ("candidate-2", self.project["id"], 0, 4, 70, json.dumps({"id": "candidate-2", "start": 0, "end": 4, "score": 70})))
        self.store.select_candidates(self.project["id"], ["candidate-2"])
        second = self.client.post(f"/projects/{self.project['id']}/renders", json={"candidate_id": "candidate-2", "template": "podcast_bold"})
        self.assertEqual(second.status_code, 202)
        self.assertNotEqual(second.json()["id"], render_id)
        next_worker = ProjectDownloadWorker(self.store, self.storage, lambda *_: {}, transcriber=lambda _: {})
        main.app.state.project_worker = next_worker
        next_worker.start()
        second_result = self.wait_render(second.json()["id"])
        next_worker.stop()
        self.assertTrue(video.is_file())
        self.assertTrue((self.storage / second_result["metadata"]["video_ref"]).is_file())

    def test_failed_render_retries_and_restart_recovers(self):
        self.ready_project()
        request, _ = self.store.create_render_request(self.project["id"], "candidate-1", "podcast_bold")
        claim = self.store.claim_next(("render",))
        self.assertIsNotNone(claim)
        failing_worker = ProjectDownloadWorker(self.store, self.storage, lambda *_: {}, transcriber=lambda _: {})
        with patch("app.services.project_worker.render_prepared_vertical_clip", side_effect=RuntimeError(str(self.root))):
            failing_worker._render(claim)
        self.assertEqual(self.store.get_render(request["id"])["status"], "failed")
        self.assertNotIn(str(self.root), self.store.get_render(request["id"])["error"])
        retried, queued = self.store.create_render_request(self.project["id"], "candidate-1", "podcast_bold")
        self.assertTrue(queued)
        self.assertEqual(retried["status"], "queued")
        claim = self.store.claim_next(("render",))
        self.assertEqual(claim["attempts"], 2)
        self.store.recover_interrupted()  # Startup recovery requeues the request and stage.
        retried, queued = self.store.create_render_request(self.project["id"], "candidate-1", "podcast_bold")
        self.assertFalse(queued)
        self.assertEqual(retried["status"], "queued")
        claim = self.store.claim_next(("render",))
        self.assertEqual(claim["attempts"], 3)
        self.store.finish_render(retried["id"], "completed", {"video_ref": f"projects/{self.project['id']}/{retried['id']}.mp4"})
        # Distinct request is retained alongside the completed artifact.
        with self.store._connection() as db:
            db.execute("INSERT INTO candidates(id,project_id,start_seconds,end_seconds,score,data_json) VALUES(?,?,?,?,?,?)", ("candidate-2", self.project["id"], 0, 4, 70, json.dumps({"id": "candidate-2", "start": 0, "end": 4, "score": 70})))
        self.store.select_candidates(self.project["id"], ["candidate-2"])
        second, _ = self.store.create_render_request(self.project["id"], "candidate-2", "podcast_bold")
        self.assertNotEqual(second["id"], request["id"])
        self.assertEqual(len(self.store.list_renders(self.project["id"])), 2)


if __name__ == "__main__":
    unittest.main()
