import json
import tempfile
import unittest
from pathlib import Path

from app.services.managed_media import ManagedMediaCatalog, ManagedMediaCatalogError


class ManagedMediaCatalogTests(unittest.TestCase):
    def test_registration_lists_only_relative_whitelisted_metadata_and_live_size(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / "source.mp4").write_bytes(b"synthetic media")
            catalog = ManagedMediaCatalog(lambda: workspace)
            catalog.register("source.mp4", title="Source", duration=12.5)

            listed = catalog.list_sources()

        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["filename"], "source.mp4")
        self.assertEqual(listed[0]["relative_path"], "source.mp4")
        self.assertEqual(listed[0]["size_bytes"], len(b"synthetic media"))
        self.assertEqual(listed[0]["duration_seconds"], 12.5)
        self.assertNotIn("absolute_path", listed[0])

    def test_corrupt_catalog_fails_closed_and_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / ".clipforge-sources.json").write_text("{broken", encoding="utf-8")
            (workspace / "new.mp4").write_bytes(b"video")
            catalog = ManagedMediaCatalog(lambda: workspace)

            with self.assertRaises(ManagedMediaCatalogError):
                catalog.list_sources()
            with self.assertRaises(ManagedMediaCatalogError):
                catalog.register("new.mp4", title="New", duration=1)

            self.assertEqual((workspace / ".clipforge-sources.json").read_text(encoding="utf-8"), "{broken")
            self.assertEqual(list(workspace.glob(".clipforge-catalog-*.partial")), [])

    def test_oversized_catalog_is_rejected_without_loading_it(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / ".clipforge-sources.json").write_bytes(b" " * (2 * 1024 * 1024 + 1))
            catalog = ManagedMediaCatalog(lambda: workspace)
            with self.assertRaises(ManagedMediaCatalogError):
                catalog.list_sources()

    def test_catalog_records_cannot_escape_workspace_or_inject_extra_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / "source.mp4").write_bytes(b"video")
            record = {
                "filename": "source.mp4", "title": "Source", "duration_seconds": 1,
                "source_url": None, "source_type": "local_upload", "imported_at": "2026-01-01T00:00:00+00:00",
                "absolute_path": str(workspace / "source.mp4"),
            }
            (workspace / ".clipforge-sources.json").write_text(json.dumps([record]), encoding="utf-8")
            result = ManagedMediaCatalog(lambda: workspace).list_sources()

        self.assertEqual(len(result), 1)
        self.assertNotIn("absolute_path", result[0])


if __name__ == "__main__":
    unittest.main()
