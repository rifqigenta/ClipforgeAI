import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError
from fastapi.testclient import TestClient

import app.main as main
from app.services.broll_service import create_broll_plan
from app.services.media_asset_library import AssetMetadataUpdate, LocalAssetLibrary
from app.services.sound_design_service import create_sound_design_plan


def approved(asset_id, category, tags, description="", duration=12.0, relative_path=None):
    return {
        "asset_id": asset_id, "category": category,
        "tags": tags, "description": description, "duration_seconds": duration,
        "approved_for_use": True, "rights_status": "commercial",
        "relative_path": relative_path or f"{category}/{asset_id}.mp4",
    }


class LocalAssetLibraryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "library"
        self.library = LocalAssetLibrary(self.root)
        for category in ("footage", "music", "ambience", "sfx"):
            (self.root / category).mkdir(parents=True)

    def tearDown(self):
        self.temp.cleanup()

    def test_scan_indexes_supported_file_and_keeps_id_stable(self):
        media = self.root / "footage" / "city.mp4"
        media.write_bytes(b"synthetic")
        probe = {"format": {"duration": "8.5"}, "streams": [{"codec_type": "video", "width": 720, "height": 1280}]}
        with patch("app.services.media_asset_library.subprocess.run", return_value=type("R", (), {"returncode": 0, "stdout": json.dumps(probe).encode()})()):
            first = self.library.scan("footage")
            asset = self.library.list_assets("footage")[0]
            second = self.library.scan("footage")
        self.assertEqual(first["indexed"], 1)
        self.assertEqual(second["updated"], 1)
        self.assertEqual(asset["relative_path"], "footage/city.mp4")
        self.assertEqual((asset["duration_seconds"], asset["width"], asset["height"]), (8.5, 720, 1280))
        self.assertEqual(self.library.list_assets("footage")[0]["asset_id"], asset["asset_id"])
        self.assertFalse(asset["approved_for_use"])

    def test_unsupported_files_and_unsafe_symlinks_are_rejected(self):
        (self.root / "footage" / "payload.exe").write_bytes(b"never execute")
        report = self.library.scan("footage")
        self.assertEqual(report["rejected"], 1)
        outside = Path(self.temp.name) / "outside.mp4"
        outside.write_bytes(b"private")
        try:
            (self.root / "footage" / "escape.mp4").symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("Symlink creation is unavailable in this environment.")
        self.assertEqual(self.library.scan("footage")["rejected"], 2)
        self.assertEqual(self.library.list_assets(), [])

    def test_library_root_symlink_is_rejected(self):
        target = Path(self.temp.name) / "outside-library"
        target.mkdir()
        link = Path(self.temp.name) / "library-link"
        try:
            link.symlink_to(target, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Directory symlink creation is unavailable in this environment.")
        with self.assertRaises(OSError):
            LocalAssetLibrary(link).scan("footage")
        self.assertFalse((target / "catalog.sqlite3").exists())

    def test_approval_requires_provenance_and_rights_evidence_fields(self):
        media = self.root / "music" / "loop.wav"
        media.write_bytes(b"audio")
        with patch("app.services.media_asset_library.LocalAssetLibrary._probe", return_value=(2.0, None, None)):
            self.library.scan("music")
        asset_id = self.library.list_assets("music")[0]["asset_id"]
        with self.assertRaises(ValueError):
            self.library.update_metadata(asset_id, AssetMetadataUpdate(rights_status="commercial", approved_for_use=True))
        with self.assertRaises(ValueError):
            self.library.update_metadata(asset_id, AssetMetadataUpdate(rights_status="prohibited", approved_for_use=True, provenance="source", license_name="x"))
        with self.assertRaises(ValueError):
            self.library.update_metadata(asset_id, AssetMetadataUpdate(rights_status="restricted", approved_for_use=True, provenance="source", license_name="License"))

    def test_unverified_and_prohibited_assets_never_resolve_for_automatic_use(self):
        media = self.root / "sfx" / "hit.wav"
        media.write_bytes(b"audio")
        with patch("app.services.media_asset_library.LocalAssetLibrary._probe", return_value=(0.5, None, None)):
            self.library.scan("sfx")
        asset_id = self.library.list_assets("sfx")[0]["asset_id"]
        with self.assertRaises(ValueError):
            self.library.resolve_approved_path(asset_id, {"sfx"})
        metadata = AssetMetadataUpdate(tags=["transition"], provenance="Creator supplied local effect", rights_status="public_domain", approved_for_use=True)
        asset = self.library.update_metadata(asset_id, metadata)
        self.assertTrue(asset["approved_for_use"])
        resolved, path = self.library.resolve_approved_path(asset_id, {"sfx"})
        self.assertEqual(path, media)
        self.assertEqual(resolved["rights_status"], "public_domain")
        with self.assertRaises(ValueError):
            self.library.resolve_approved_path(asset_id, {"music"})

    def test_changed_asset_is_removed_from_automatic_use_until_reapproved(self):
        media = self.root / "footage" / "landscape.mp4"
        media.write_bytes(b"original")
        with patch.object(self.library, "_probe", return_value=(2.0, 320, 240)):
            self.library.scan("footage")
        asset_id = self.library.list_assets("footage")[0]["asset_id"]
        self.library.update_metadata(asset_id, AssetMetadataUpdate(tags=["landscape"], provenance="User provided", rights_status="public_domain", approved_for_use=True))
        self.assertEqual(len(self.library.available_approved_assets()), 1)
        media.write_bytes(b"modified contents")
        self.assertEqual(self.library.available_approved_assets(), [])
        with patch.object(self.library, "_probe", return_value=(2.0, 320, 240)):
            self.library.scan("footage")
        refreshed = self.library.get_asset(asset_id)
        self.assertEqual(refreshed["rights_status"], "unverified")
        self.assertFalse(refreshed["approved_for_use"])

    def test_corrupted_traversal_reference_is_rejected(self):
        media = self.root / "footage" / "safe.mp4"
        media.write_bytes(b"synthetic")
        with patch.object(self.library, "_probe", return_value=(2.0, 320, 240)):
            self.library.scan("footage")
        asset_id = self.library.list_assets("footage")[0]["asset_id"]
        self.library.update_metadata(asset_id, AssetMetadataUpdate(provenance="User source", rights_status="public_domain", approved_for_use=True))
        with closing(sqlite3.connect(self.library.database)) as connection:
            connection.execute("UPDATE assets SET relative_path=? WHERE asset_id=?", ("../outside.mp4", asset_id))
            connection.commit()
        with self.assertRaises(ValueError):
            self.library.resolve_approved_path(asset_id)

    def test_metadata_models_reject_extra_and_oversized_values(self):
        with self.assertRaises(ValidationError):
            AssetMetadataUpdate(absolute_path="C:\\private")
        with self.assertRaises(ValidationError):
            AssetMetadataUpdate(tags=["x" * 49])

    def test_asset_api_returns_relative_metadata_and_updates_rights_without_paths(self):
        media = self.root / "footage" / "bridge.mp4"
        media.write_bytes(b"synthetic")
        with patch.object(self.library, "_probe", return_value=(4.0, 640, 360)), patch.object(main, "asset_library", self.library):
            client = TestClient(main.app)
            scan = client.post("/library/scan", json={"category": "footage"})
            self.assertEqual(scan.status_code, 200, scan.text)
            asset_id = client.get("/library/assets?category=footage").json()["assets"][0]["asset_id"]
            response = client.post("/library/metadata", json={
                "asset_id": asset_id,
                "metadata": {"tags": ["bridge"], "description": "Local bridge footage", "provenance": "User-provided video",
                             "rights_status": "public_domain", "license_name": "", "restrictions": "", "approved_for_use": True},
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["relative_path"], "footage/bridge.mp4")
        self.assertNotIn(str(self.root), response.text)


class BrollPlanningTests(unittest.TestCase):
    def test_relevance_ranking_rights_filter_and_deterministic_order(self):
        assets = [
            approved("a" * 32, "footage", ["ocean", "travel"], "coastal waves"),
            approved("b" * 32, "footage", ["ocean", "travel"], "ocean water"),
            {**approved("c" * 32, "footage", ["ocean"], "ocean"), "approved_for_use": False},
            {**approved("d" * 32, "footage", ["ocean"], "ocean"), "rights_status": "unverified"},
        ]
        segments = [{"text": "The ocean waves near our coast", "start": 0.0, "end": 5.0}, {"text": "Ocean water near the coast", "start": 10.0, "end": 15.0}]
        first = create_broll_plan(text="The ocean waves near our coast", duration=20, style_family_id="cinematic_storytelling", strategy="licensed_local_when_available", assets=assets, segments=segments)
        second = create_broll_plan(text="The ocean waves near our coast", duration=20, style_family_id="cinematic_storytelling", strategy="licensed_local_when_available", assets=assets, segments=segments)
        self.assertEqual(first.model_dump(), second.model_dump())
        self.assertEqual(first.placements[0].asset_id, "a" * 32)
        self.assertEqual(len(first.placements), 2)
        self.assertFalse(first.placements[0].start < first.placements[1].start + first.placements[1].duration and first.placements[1].start < first.placements[0].start + first.placements[0].duration)
        self.assertEqual(first.visual_analysis, "not_performed")
        self.assertIn("not analyzed", first.placements[0].rationale)

    def test_duration_preference_avoidance_and_graphic_fallback_are_bounded(self):
        assets = [approved("a" * 32, "footage", ["kitchen"], "cooking prep", duration=0.05)]
        plan = create_broll_plan(text="A recipe needs a pan", duration=1.0, style_family_id="modern_explainer", strategy="licensed_local_when_available", assets=assets, preferred_tags=["kitchen"], segments=[{"text": "A recipe needs a pan", "start": 0, "end": 1}])
        self.assertEqual(plan.placements, ())
        self.assertLessEqual(len(plan.motion_graphics), 2)
        self.assertEqual(plan.motion_graphics[0].content_source, "transcript_excerpt")
        empty = create_broll_plan(text="", duration=0.3, style_family_id="minimal_editorial", strategy="motion_graphics_only", assets=[])
        self.assertEqual(empty.motion_graphics[0].treatment, "abstract_shapes")
        disabled = create_broll_plan(text="ocean", duration=10, style_family_id="cinematic_storytelling", strategy="none", assets=[])
        self.assertEqual(disabled.motion_graphics, ())


class SoundDesignPlanningTests(unittest.TestCase):
    def test_approved_music_ambience_and_transition_sfx_are_selected_with_bounds(self):
        assets = [
            approved("a" * 32, "music", ["cinematic"], duration=30),
            approved("b" * 32, "ambience", ["forest", "ambience"], duration=20, relative_path="ambience/forest.wav"),
            approved("c" * 32, "sfx", ["transition"], duration=1, relative_path="sfx/whoosh.wav"),
            {**approved("d" * 32, "music", ["cinematic"]), "approved_for_use": False},
        ]
        plan = create_sound_design_plan(duration=18, style_family_id="cinematic_storytelling", enabled=True, assets=assets, preferred_tags=["forest"], transition_preset="cross_dissolve")
        self.assertEqual([layer.role for layer in plan.layers], ["music", "ambience", "sfx"])
        self.assertEqual(plan.layers[0].duration, 18)
        self.assertTrue(plan.layers[0].duck_under_speech)
        self.assertEqual(plan.layers[-1].start, 0)
        self.assertTrue(all(layer.volume <= 0.35 and layer.start + layer.duration <= 18 for layer in plan.layers))

    def test_missing_assets_is_silent_and_disabled_preserves_source(self):
        plan = create_sound_design_plan(duration=4, style_family_id="minimal_editorial", enabled=True, assets=[])
        self.assertEqual(plan.layers, ())
        self.assertEqual(plan.ducking, "none")
        disabled = create_sound_design_plan(duration=4, style_family_id="minimal_editorial", enabled=False, assets=[])
        self.assertFalse(disabled.enabled)
        self.assertEqual(disabled.source_gain, 1)


if __name__ == "__main__":
    unittest.main()

