"""SQLite migration, state-machine, concurrency, and recovery tests."""

import tempfile
import threading
import unittest
from pathlib import Path

from app.services.project_store import PIPELINE_STAGES, ProjectStore


class ProjectStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "state" / "projects.sqlite3"
        self.store = ProjectStore(self.path)
        self.store.migrate()

    def tearDown(self):
        self.temp.cleanup()

    def project(self, key="abcdefghijk"):
        return self.store.create_or_get(f"https://www.youtube.com/watch?v={key}", key, {"clips": 3})[0]

    def test_empty_and_old_database_migrate_repeatedly(self):
        project = self.project()
        self.store.migrate()
        self.assertEqual(len(project["stages"]), len(PIPELINE_STAGES))
        # Simulate schema version 1 without attempts and reopen/migrate additively.
        with self.store._connection() as db:
            db.execute("ALTER TABLE stages DROP COLUMN attempts")
            db.execute("UPDATE schema_version SET version=1")
        reopened = ProjectStore(self.path)
        reopened.migrate()
        reopened.migrate()
        self.assertIn("attempts", {row[1] for row in self._columns(reopened)})

    @staticmethod
    def _columns(store):
        with store._connection() as db:
            return db.execute("PRAGMA table_info(stages)").fetchall()

    def test_fifo_claim_and_empty_claim(self):
        first = self.project("abcdefghijk")
        second = self.project("lmnopqrstuv")
        claim = self.store.claim_next()
        self.assertEqual((claim["project_id"], claim["name"]), (first["id"], "download"))
        self.store.transition_stage(first["id"], "download", "completed", output={"filename": "a.mp4"})
        claim = self.store.claim_next()
        self.assertEqual((claim["project_id"], claim["name"]), (first["id"], "transcribe"))
        next_claim = self.store.claim_next()
        self.assertEqual((next_claim["project_id"], next_claim["name"]), (second["id"], "download"))

    def test_two_connections_cannot_claim_same_stage(self):
        project = self.project()
        stores = [ProjectStore(self.path), ProjectStore(self.path)]
        barrier = threading.Barrier(2)
        claims = []
        def claim(store):
            barrier.wait()
            claims.append(store.claim_next())
        threads = [threading.Thread(target=claim, args=(store,)) for store in stores]
        for thread in threads: thread.start()
        for thread in threads: thread.join(5)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(sum(item is not None for item in claims), 1)
        self.assertEqual(claims[0]["project_id"] if claims[0] else claims[1]["project_id"], project["id"])

    def test_valid_invalid_failure_retry_and_completion(self):
        project = self.project()
        with self.assertRaisesRegex(ValueError, "Invalid pipeline stage transition"):
            self.store.transition_stage(project["id"], "download", "completed")
        claimed = self.store.claim_next()
        self.assertEqual(claimed["status"], "running")
        self.assertEqual(claimed["attempts"], 1)
        self.assertTrue(self.store.transition_stage(project["id"], "download", "failed", error="Download unavailable."))
        with self.assertRaisesRegex(ValueError, "failed -> completed"):
            self.store.transition_stage(project["id"], "download", "completed")
        self.store.retry_stage(project["id"], "download")
        claimed = self.store.claim_next()
        self.assertEqual(claimed["attempts"], 2)
        self.store.transition_stage(project["id"], "download", "completed", output={"filename": "fixture.mp4"})
        self.assertEqual(self.store.get_project(project["id"])["stages"][0]["status"], "completed")

    def test_recovery_is_idempotent_preserves_completed_and_can_resume(self):
        project = self.project()
        self.store.claim_next()
        self.store.transition_stage(project["id"], "download", "completed", output={"filename": "done.mp4"})
        # Later queued stage is claimed to model interruption in progress.
        self.store.claim_next()
        reopened = ProjectStore(self.path)
        self.assertEqual(reopened.recover_interrupted(), 1)
        self.assertEqual(reopened.recover_interrupted(), 0)
        after = reopened.get_project(project["id"])
        stages = {stage["name"]: stage for stage in after["stages"]}
        self.assertEqual(stages["download"]["status"], "completed")
        self.assertEqual(stages["transcribe"]["status"], "queued")
        claim = reopened.claim_next()
        self.assertEqual(claim["name"], "transcribe")

    def test_dedupe_video_id_even_when_options_differ(self):
        first = self.project()
        created = True
        same, created_again = self.store.create_or_get("https://youtu.be/abcdefghijk", "abcdefghijk", {"clips": 9})
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(first["id"], same["id"])


if __name__ == "__main__":
    unittest.main()
