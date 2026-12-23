"""Dependency-free migration and persistence checks for ProjectStore."""

import tempfile
import unittest
from pathlib import Path

from app.services.project_store import PIPELINE_STAGES, ProjectStore


class ProjectStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = ProjectStore(Path(self.temp.name) / "state" / "projects.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def test_empty_database_migrates_idempotently_and_creates_stages(self):
        self.store.migrate()
        self.store.migrate()
        project = self.store.create_project(
            "https://www.youtube.com/watch?v=abcdefghijk", "youtube:abcdefghijk", {"clips": 3}
        )
        self.assertEqual([stage["name"] for stage in project["stages"]], list(PIPELINE_STAGES))
        self.assertEqual(project["options"], {"clips": 3})

    def test_stage_output_and_status_survive_store_restart(self):
        self.store.migrate()
        project = self.store.create_project("https://example.test/video", "sha256:sample", {})
        self.store.update_stage(project["id"], "download", "running", inputs={"quality": "best"})
        self.store.update_stage(project["id"], "download", "completed", output={"filename": "source.mp4"})
        reopened = ProjectStore(self.store.path)
        result = reopened.get_project(project["id"])
        download = next(stage for stage in result["stages"] if stage["name"] == "download")
        self.assertEqual(download["status"], "completed")
        self.assertEqual(download["input"], {"quality": "best"})
        self.assertEqual(download["output"], {"filename": "source.mp4"})

    def test_source_lookup_and_validation(self):
        self.store.migrate()
        project = self.store.create_project("https://example.test/video", "same", {})
        self.assertEqual(self.store.find_by_source("same")[0]["id"], project["id"])
        with self.assertRaises(ValueError):
            self.store.update_stage(project["id"], "download", "invented")


if __name__ == "__main__":
    unittest.main()
