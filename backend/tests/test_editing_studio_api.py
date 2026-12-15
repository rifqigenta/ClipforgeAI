import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.main as main
from app.services.editing_configuration import configuration_for_variant
from app.services.media_asset_library import LocalAssetLibrary


class EditingStudioApiTests(unittest.TestCase):
    def test_source_preview_is_workspace_confined_and_supports_byte_ranges(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary) / "media"
            workspace.mkdir()
            (workspace / "source.mp4").write_bytes(b"0123456789")
            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                with TestClient(main.app) as client:
                    response = client.get("/media/source.mp4/preview", headers={"Range": "bytes=3-6"})
                    missing = client.get("/media/../outside.mp4/preview")
                    unsupported = client.get("/media/secret.txt/preview")
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.content, b"3456")
            self.assertEqual(response.headers["content-range"], "bytes 3-6/10")
            self.assertEqual(response.headers["content-disposition"], "inline; filename*=UTF-8''source.mp4")
            self.assertEqual(missing.status_code, 404)
            self.assertEqual(unsupported.status_code, 415)
            self.assertNotIn(temporary, response.text)

    def test_registered_styles_returns_only_registered_validated_configurations(self):
        with TestClient(main.app) as client:
            response = client.get("/editing/styles")
        self.assertEqual(response.status_code, 200)
        families = response.json()["families"]
        self.assertEqual(len(families), 6)
        flattened = [variant for family in families for variant in family["variants"]]
        self.assertEqual(len(flattened), 12)
        self.assertEqual({item["id"] for item in flattened}, {variant.id for family in main.STYLE_FAMILIES for variant in family.variants})
        self.assertTrue(all(item["configuration"]["style_variant_id"] == item["id"] for item in flattened))

    def test_read_only_plan_uses_canonical_planners_and_returns_no_absolute_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            library = LocalAssetLibrary(Path(temporary) / "library")
            configuration = configuration_for_variant("editorial_classic").model_dump(mode="json")
            configuration["b_roll_strategy"] = "motion_graphics_only"
            payload = {
                "input_clip_filename": "a" * 32 + ".mp4", "source_start_seconds": 0,
                "duration_seconds": 10, "fps": 30, "configuration": configuration,
                "captions": [{"text": "A transcript excerpt", "start": 1, "end": 4, "words": []}],
            }
            with patch.object(main, "asset_library", library), patch.object(main, "validate_source_clip", return_value=(Path("safe.mp4"), 10.0)):
                with TestClient(main.app) as client:
                    response = client.post("/editing/plan", json=payload)
            self.assertEqual(response.status_code, 200, response.text)
            plan = response.json()
            self.assertEqual(plan["broll"]["visual_analysis"], "not_performed")
            self.assertEqual(plan["broll"]["placements"], [])
            self.assertEqual(plan["broll"]["motion_graphics"][0]["content_source"], "transcript_excerpt")
            self.assertEqual(plan["sound_design"]["layers"], [])
            self.assertNotIn(temporary, response.text)

    def test_plan_rejects_invalid_managed_clip_before_asset_planning(self):
        payload = {
            "input_clip_filename": "../outside.mp4", "duration_seconds": 10,
            "configuration": configuration_for_variant("editorial_classic").model_dump(mode="json"),
        }
        with TestClient(main.app) as client:
            response = client.post("/editing/plan", json=payload)
        self.assertEqual(response.status_code, 422)


if __name__ == "__main__":
    unittest.main()
