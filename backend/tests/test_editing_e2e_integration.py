"""Opt-in FastAPI-to-Remotion integration using only generated local media.

Run with CLIPFORGE_RUN_REAL_RENDER_E2E=1 from backend/.venv after provisioning
the pinned Remotion browser. The test serializes against renderer/workspace.
"""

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
from app.services.editing_configuration import configuration_for_variant
from app.services.media_asset_library import AssetMetadataUpdate, LocalAssetLibrary


REAL_RENDER_ENABLED = os.environ.get("CLIPFORGE_RUN_REAL_RENDER_E2E") == "1"
TOOLS_AVAILABLE = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


@unittest.skipUnless(REAL_RENDER_ENABLED and TOOLS_AVAILABLE, "set CLIPFORGE_RUN_REAL_RENDER_E2E=1 with local FFmpeg and the provisioned Remotion browser")
class EditingFastApiRemotionIntegrationTests(unittest.TestCase):
    def test_minimal_editorial_candidate_matched_render_reaches_managed_download(self):
        renderer = Path(__file__).resolve().parents[2] / "renderer"
        with tempfile.TemporaryDirectory(prefix="clipforge-minimal-editorial-") as directory:
            root = Path(directory)
            media, clips = root / "media", root / "clips"
            media.mkdir()
            source = root / "minimal-source.mp4"
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x28323b:size=320x240:rate=24:duration=5", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=5", "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source)],
                check=True, timeout=30, shell=False, capture_output=True,
            )
            store = main.ClipOutputStore(lambda: clips)
            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(media)}), \
                    patch.object(main, "CLIPS_DIR", clips), \
                    patch.object(main, "clip_output_store", store), \
                    patch.object(main, "asset_library", LocalAssetLibrary(root / "library")), \
                    patch.object(main, "RENDERER_DIR", renderer), \
                    TestClient(main.app) as client:
                uploaded = client.post("/media", content=source.read_bytes(), headers={"X-Filename": "minimal.mp4"})
                self.assertEqual(uploaded.status_code, 201, uploaded.text)
                highlights = client.post("/video/highlights", json={
                    "duration": 5, "min_clip_duration": 2, "target_clip_duration": 3,
                    "max_clip_duration": 4, "segments": [
                        {"start": 0.2, "end": 1.1, "text": "A clear idea begins here."},
                        {"start": 1.2, "end": 2.3, "text": "A second useful point follows."},
                        {"start": 2.4, "end": 3.5, "text": "This finishes the thought."},
                    ],
                })
                self.assertEqual(highlights.status_code, 200, highlights.text)
                candidate = highlights.json()["candidates"][0]
                base = client.post("/jobs/clips", json={
                    "input_path": "minimal.mp4", "start": candidate["start"],
                    "duration": candidate["duration"], "vertical": False,
                })
                self.assertEqual(base.status_code, 202, base.text)
                base_id = base.json()["job_id"]
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    base_state = client.get(f"/jobs/{base_id}").json()
                    if base_state["status"] in {"completed", "failed", "cancelled"}:
                        break
                    time.sleep(0.1)
                self.assertEqual(base_state["status"], "completed", base_state)
                self.assertEqual(base_state["metadata"]["kind"], "editing_base_clip")
                self.assertEqual(base_state["metadata"]["source_input_path"], "minimal.mp4")
                self.assertAlmostEqual(base_state["metadata"]["source_start_seconds"], candidate["start"])
                self.assertAlmostEqual(base_state["metadata"]["duration_seconds"], candidate["duration"])

                configuration = configuration_for_variant("editorial_classic").model_dump(mode="json")
                payload = {
                    "input_clip_filename": base_state["output_filename"],
                    "source_start_seconds": 0,
                    "duration_seconds": candidate["duration"],
                    "fps": 24,
                    "configuration": configuration,
                    "captions": [{"text": "A safe caption stays within frame", "start": 0.2, "end": min(2.7, candidate["duration"] - 0.1), "words": []}],
                }
                plan = client.post("/editing/plan", json=payload)
                self.assertEqual(plan.status_code, 200, plan.text)
                submission = client.post("/jobs/editing", json=payload)
                self.assertEqual(submission.status_code, 202, submission.text)
                render_id = submission.json()["job_id"]
                deadline = time.monotonic() + 330
                while time.monotonic() < deadline:
                    rendered = client.get(f"/jobs/{render_id}").json()
                    if rendered["status"] in {"completed", "failed", "cancelled"}:
                        break
                    time.sleep(0.2)
                self.assertEqual(rendered["status"], "completed", rendered)
                self.assertEqual(rendered["metadata"]["style_family_id"], "minimal_editorial")
                self.assertEqual(rendered["metadata"]["style_variant_id"], "editorial_classic")
                output = clips / rendered["output_filename"]
                self.assertTrue(store.contains(output.name))
                preview = client.get(f"/clips/{output.name}/preview", headers={"Range": "bytes=0-99"})
                self.assertEqual(preview.status_code, 206)
                probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height", "-of", "json", str(output)], check=True, timeout=15, shell=False, capture_output=True, text=True)
                facts = json.loads(probe.stdout)
                video = next(stream for stream in facts["streams"] if stream["codec_type"] == "video")
                self.assertEqual((video["width"], video["height"]), (720, 1280))
                self.assertTrue(any(stream["codec_type"] == "audio" for stream in facts["streams"]))
                frame = subprocess.run(
                    ["ffmpeg", "-v", "error", "-ss", "1", "-i", str(output), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
                    check=True, timeout=20, shell=False, capture_output=True,
                ).stdout
                self.assertEqual(len(frame), 720 * 1280 * 3)
                bright_caption_pixels = 0
                bright_border_pixels = 0
                for y in range(1280):
                    for x in range(720):
                        offset = (y * 720 + x) * 3
                        red, green, blue = frame[offset:offset + 3]
                        bright = red > 220 and green > 220 and blue > 220
                        if 850 <= y <= 1160 and 32 <= x <= 688 and bright:
                            bright_caption_pixels += 1
                        if (x < 12 or x >= 708 or y < 12 or y >= 1268) and bright:
                            bright_border_pixels += 1
                self.assertGreater(bright_caption_pixels, 50, "the rendered caption should be visible in the safe lower area")
                self.assertEqual(bright_border_pixels, 0, "bright subtitle pixels must remain inside the frame-safe border")

    def test_upload_director_plan_cancel_and_managed_render_lifecycle(self):
        renderer = Path(__file__).resolve().parents[2] / "renderer"
        render_duration = float(os.environ.get("CLIPFORGE_E2E_DURATION_SECONDS", "3"))
        self.assertIn(render_duration, {3.0, 20.0, 90.0}, "synthetic benchmark duration must be 3, 20, or 90 seconds")
        source_duration = render_duration + 2
        with tempfile.TemporaryDirectory(prefix="clipforge-b7-e2e-") as directory:
            root = Path(directory)
            media = root / "media"
            clips = root / "clips"
            library = LocalAssetLibrary(root / "library")
            media.mkdir()
            source_file = root / "source.mp4"
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                 f"color=c=0x202830:size=320x240:rate=24:duration={source_duration}", "-f", "lavfi", "-i",
                 f"sine=frequency=440:sample_rate=48000:duration={source_duration}", "-shortest", "-c:v", "libx264",
                 "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source_file)],
                check=True, timeout=30, shell=False, capture_output=True,
            )
            asset_specs = [
                ("footage", "synthetic-footage.mp4", ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=red:size=320x240:rate=24:duration=2", "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]),
                ("music", "synthetic-music.wav", ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=3", "-c:a", "pcm_s16le"]),
                ("ambience", "synthetic-ambience.wav", ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=48000:duration=3", "-c:a", "pcm_s16le"]),
                ("sfx", "synthetic-transition.wav", ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=990:sample_rate=48000:duration=1", "-c:a", "pcm_s16le"]),
            ]
            library_root = root / "library"
            for category, filename, command in asset_specs:
                category_dir = library_root / category
                category_dir.mkdir(parents=True, exist_ok=True)
                subprocess.run([*command, str(category_dir / filename)], check=True, timeout=30, shell=False, capture_output=True)
            managed_store = main.ClipOutputStore(lambda: clips)
            transcription = {
                "language": "en", "duration": source_duration,
                "segments": [
                    {"start": 0.2, "end": 1.8, "text": "Ocean waves move along the quiet shoreline.", "words": []},
                    {"start": 2.0, "end": source_duration - 0.8, "text": "Blue water returns across the open coast.", "words": []},
                ],
            }
            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(media)}), \
                    patch.object(main, "CLIPS_DIR", clips), \
                    patch.object(main, "clip_output_store", managed_store), \
                    patch.object(main, "asset_library", library), \
                    patch.object(main, "RENDERER_DIR", renderer), \
                    TestClient(main.app) as client:
                for category, _, _ in asset_specs:
                    scan = client.post("/library/scan", json={"category": category})
                    self.assertEqual(scan.status_code, 200, scan.text)
                scanned_assets = client.get("/library/assets").json()["assets"]
                category_tags = {
                    "footage": ["ocean", "waves", "shoreline"],
                    "music": ["cinematic", "instrumental"],
                    "ambience": ["cinematic", "ambient"],
                    "sfx": ["transition"],
                }
                for asset in scanned_assets:
                    updated = library.update_metadata(asset["asset_id"], AssetMetadataUpdate(
                        tags=category_tags[asset["category"]],
                        description=f"Synthetic {asset['category']} fixture.",
                        provenance="Generated locally for integration testing.",
                        rights_status="public_domain", approved_for_use=True,
                    ))
                    self.assertIsNotNone(updated)
                uploaded = client.post("/media", content=source_file.read_bytes(), headers={"X-Filename": "synthetic.mp4"})
                self.assertEqual(uploaded.status_code, 201, uploaded.text)
                source_preview = client.get("/media/synthetic.mp4/preview", headers={"Range": "bytes=0-31"})
                self.assertEqual(source_preview.status_code, 206)
                self.assertEqual(len(source_preview.content), 32)

                highlights = client.post("/video/highlights", json={
                    "duration": source_duration, "segments": transcription["segments"],
                    "min_clip_duration": min(2, render_duration), "target_clip_duration": min(3, render_duration), "max_clip_duration": min(4, render_duration + 1),
                })
                self.assertEqual(highlights.status_code, 200, highlights.text)
                candidate = highlights.json()["candidates"][0]
                director = client.post("/editing/direct", json={
                    "transcription": transcription, "clip_start": candidate["start"],
                    "clip_end": candidate["end"], "highlight_metadata": candidate,
                })
                self.assertEqual(director.status_code, 200, director.text)
                registry = client.get("/editing/styles").json()["families"]
                alternative = next(
                    variant["configuration"]
                    for family in registry if family["id"] == "cinematic_storytelling"
                    for variant in family["variants"] if variant["id"] == "cinematic_reflective"
                )
                self.assertEqual(alternative["style_variant_id"], "cinematic_reflective")

                base = client.post("/video/clip", json={
                    "input_path": "synthetic.mp4", "start": 0, "duration": source_duration - 0.5, "vertical": False,
                })
                self.assertEqual(base.status_code, 200, base.text)
                payload = {
                    "input_clip_filename": base.json()["output"], "source_start_seconds": 0,
                    "duration_seconds": render_duration, "fps": 24, "configuration": alternative,
                    "captions": [{"text": "Ocean waves across the shoreline", "start": 0.2, "end": render_duration - 0.2, "words": []}],
                }
                plan = client.post("/editing/plan", json=payload)
                self.assertEqual(plan.status_code, 200, plan.text)
                self.assertNotIn(str(root), plan.text)
                self.assertEqual(plan.json()["broll"]["visual_analysis"], "not_performed")
                self.assertTrue(plan.json()["broll"]["placements"])
                self.assertTrue(plan.json()["broll"]["motion_graphics"])
                self.assertEqual({layer["role"] for layer in plan.json()["sound_design"]["layers"]}, {"music", "ambience", "sfx"})

                cancelled_submit = client.post("/jobs/editing", json=payload)
                self.assertEqual(cancelled_submit.status_code, 202, cancelled_submit.text)
                cancelled_id = cancelled_submit.json()["job_id"]
                deadline = time.monotonic() + 90
                stage = None
                while time.monotonic() < deadline:
                    state = client.get(f"/jobs/{cancelled_id}").json()
                    stage = state.get("stage")
                    if stage == "rendering":
                        # Let the renderer subprocess start before exercising Windows tree cancellation.
                        time.sleep(1.0)
                        break
                    if state["status"] in {"failed", "cancelled"}:
                        break
                    time.sleep(0.05)
                if stage != "rendering":
                    self.fail(f"Renderer never reached its rendering stage: {state}")
                cancel_started = time.monotonic()
                response = client.post(f"/jobs/{cancelled_id}/cancel")
                self.assertEqual(response.status_code, 200, response.text)
                while time.monotonic() < deadline:
                    state = client.get(f"/jobs/{cancelled_id}").json()
                    if state["status"] in {"cancelled", "failed", "completed"}:
                        break
                    time.sleep(0.05)
                self.assertEqual(state["status"], "cancelled", state)
                self.assertLess(time.monotonic() - cancel_started, 40)
                cancel_elapsed = time.monotonic() - cancel_started
                self.assertEqual(len(client.get("/clips").json()["clips"]), 1, "cancelled render must not publish another managed output")
                self.assertFalse((renderer / "workspace" / ".render.lock").exists(), "cancelled renderer must release its workspace lock")
                self.assertEqual(list((renderer / "workspace" / "jobs").iterdir()), [], "cancelled renderer must remove its worker workspace")

                complete_started = time.monotonic()
                completed_submit = client.post("/jobs/editing", json=payload)
                self.assertEqual(completed_submit.status_code, 202, completed_submit.text)
                complete_id = completed_submit.json()["job_id"]
                deadline = time.monotonic() + 330
                stages = {completed_submit.json().get("stage")}
                while time.monotonic() < deadline:
                    state = client.get(f"/jobs/{complete_id}").json()
                    stages.add(state.get("stage"))
                    if state["status"] in {"completed", "failed", "cancelled"}:
                        break
                    time.sleep(0.1)
                self.assertEqual(state["status"], "completed", state)
                self.assertIn("rendering", stages)
                output_name = state["output_filename"]
                self.assertTrue(managed_store.contains(output_name))
                preview = client.get(f"/clips/{output_name}/preview", headers={"Range": "bytes=0-99"})
                output = client.get(f"/jobs/{complete_id}/output", headers={"Range": "bytes=0-99"})
                self.assertEqual(preview.status_code, 206)
                self.assertEqual(output.status_code, 206)
                self.assertEqual(preview.content, output.content)
                probe = subprocess.run(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height,avg_frame_rate",
                     "-of", "json", str(clips / output_name)],
                    check=True, timeout=15, shell=False, capture_output=True, text=True,
                )
                facts = json.loads(probe.stdout)
                video = next(stream for stream in facts["streams"] if stream["codec_type"] == "video")
                self.assertEqual((video["width"], video["height"]), (720, 1280))
                self.assertEqual(video["avg_frame_rate"], "24/1")
                self.assertTrue(any(stream["codec_type"] == "audio" for stream in facts["streams"]))
                self.assertLessEqual(abs(float(facts["format"]["duration"]) - render_duration), 0.12)
                self.assertLessEqual((clips / output_name).stat().st_size, 512 * 1024 * 1024)
                print(json.dumps({
                    "integration": "FastAPI-to-Remotion synthetic",
                    "cancel_seconds": round(cancel_elapsed, 2),
                    "complete_seconds": round(time.monotonic() - complete_started, 2),
                    "output_bytes": (clips / output_name).stat().st_size,
                    "dimensions": [video["width"], video["height"]],
                    "duration_seconds": float(facts["format"]["duration"]),
                    "source_audio": True,
                    "broll_footage": len(state["metadata"]["editing_plan"]["broll"]["placements"]),
                    "broll_graphics": len(state["metadata"]["editing_plan"]["broll"]["motion_graphics"]),
                    "sound_layers": len(state["metadata"]["editing_plan"]["sound_design"]["layers"]),
                }))


if __name__ == "__main__":
    unittest.main()
