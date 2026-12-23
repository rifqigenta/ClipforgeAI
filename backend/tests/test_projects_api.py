import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.main as main
from app.services.project_store import ProjectStore


class ProjectsApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "projects.sqlite3"
        self.env = patch.dict(os.environ, {"CLIPFORGE_PROJECT_DB": str(self.db), "CLIPFORGE_PROJECT_WORKER_ENABLED": "0"})
        self.env.start()
        self.client = TestClient(main.app)
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.env.stop()
        self.temp.cleanup()

    def create(self, url="https://www.youtube.com/watch?v=dQw4w9WgXcQ", clips=3):
        return self.client.post("/projects", json={"url": url, "clip_count": clips})

    def test_create_validation_dedupe_and_options_policy(self):
        first = self.create()
        self.assertEqual(first.status_code, 201)
        project = first.json()["project"]
        self.assertTrue(first.json()["created"])
        self.assertEqual(project["stages"][0]["status"], "queued")
        again = self.create("https://youtu.be/dQw4w9WgXcQ", 5)
        self.assertEqual(again.status_code, 200)
        self.assertFalse(again.json()["created"])
        self.assertEqual(again.json()["project"]["id"], project["id"])
        self.assertEqual(again.json()["project"]["clip_count"], 5)
        self.assertEqual(self.create("https://invalid.example/video").status_code, 422)
        self.assertEqual(self.client.post("/projects", json={"url": "https://youtu.be/dQw4w9WgXcQ", "clip_count": 0}).status_code, 422)
        store = ProjectStore(self.db)
        store.claim_next()
        store.transition_stage(project["id"], "download", "completed", output={"filename": "safe.mp4"})
        store.claim_next()
        store.transition_stage(project["id"], "transcribe", "completed")
        store.claim_next()
        locked = self.create("https://youtu.be/dQw4w9WgXcQ", 7)
        self.assertEqual(locked.status_code, 409)
        self.assertEqual(locked.json()["detail"]["code"], "clip_count_locked")

    def test_list_detail_retry_and_reopen(self):
        project = self.create().json()["project"]
        listed = self.client.get("/projects?limit=5&offset=0")
        self.assertEqual(listed.json()["total"], 1)
        self.assertEqual(self.client.get(f"/projects/{project['id']}").status_code, 200)
        self.assertEqual(self.client.get("/projects/not-found").status_code, 404)
        store = ProjectStore(self.db)
        claimed = store.claim_next()
        store.transition_stage(project["id"], claimed["name"], "failed", error="Safe failure.")
        retried = self.client.post(f"/projects/{project['id']}/retry")
        self.assertEqual(retried.status_code, 200)
        self.assertEqual(retried.json()["stages"][0]["status"], "queued")
        # Queued retry is idempotent and returns current state.
        self.assertEqual(self.client.post(f"/projects/{project['id']}/retry").status_code, 200)
        reopened = ProjectStore(self.db)
        self.assertEqual(reopened.get_project(project["id"])["id"], project["id"])
        self.assertNotIn(str(self.db), self.client.get(f"/projects/{project['id']}").text)

    def test_retry_cancelled_completed_conflict_and_dedupe_does_not_reset(self):
        project = self.create().json()["project"]
        store = ProjectStore(self.db)
        claim = store.claim_next()
        store.transition_stage(project["id"], claim["name"], "cancelled")
        self.assertEqual(self.client.post(f"/projects/{project['id']}/retry").json()["stages"][0]["status"], "queued")
        store.claim_next()
        store.transition_stage(project["id"], "download", "completed", output={"filename": "fixture.mp4"})
        # Exhaust remaining stages through explicit store transitions.
        for name in ("transcribe", "analyze"):
            store.claim_next()
            store.transition_stage(project["id"], name, "completed")
        store.save_candidates(project["id"], [{"id": "selected", "start": 0, "end": 1, "score": 50}])
        store.select_candidates(project["id"], ["selected"])
        store.create_render_request(project["id"], "selected", "podcast_bold")
        store.claim_next()
        store.transition_stage(project["id"], "render", "completed")
        for name in ("approval", "upload"):
            store.claim_next()
            store.transition_stage(project["id"], name, "completed")
        self.assertEqual(self.client.post(f"/projects/{project['id']}/retry").status_code, 409)
        same = self.create("https://youtu.be/dQw4w9WgXcQ", 3).json()["project"]
        self.assertEqual(same["stages"][0]["status"], "completed")


if __name__ == "__main__":
    unittest.main()
