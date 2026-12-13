import time
import unittest
from pathlib import Path
import tempfile
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.main as main


def transcript():
    return {
        "duration": 12,
        "segments": [{
            "start": 1,
            "end": 4,
            "text": "What a useful example!",
            "words": [
                {"start": 1, "end": 1.5, "word": "What"},
                {"start": 1.6, "end": 1.9, "word": "a"},
                {"start": 2, "end": 2.5, "word": "useful"},
                {"start": 2.6, "end": 3.2, "word": "example!"},
            ],
        }],
    }


class SubtitleAPITests(unittest.TestCase):
    def test_subtitle_endpoint_returns_srt_structured_cues_and_template(self):
        with patch("app.main.check_media_tools", return_value={"ffmpeg": "test", "ffprobe": "test"}):
            with TestClient(main.app) as client:
                response = client.post("/video/subtitles", json={
                    "transcription": transcript(),
                    "template_id": "highlight",
                    "font_size": 56,
                    "alignment": 8,
                })
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["format"], "srt")
        self.assertEqual(payload["mode"], "word")
        self.assertEqual(payload["template"]["id"], "highlight")
        self.assertEqual(payload["template"]["settings"]["font_size"], 56)
        self.assertEqual(payload["template"]["settings"]["alignment"], 8)
        self.assertIn("What a useful example!", payload["srt"])

    def test_subtitle_endpoint_rejects_invalid_template_and_transcript(self):
        with patch("app.main.check_media_tools", return_value={"ffmpeg": "test", "ffprobe": "test"}):
            with TestClient(main.app) as client:
                invalid_template = client.post("/video/subtitles", json={
                    "transcription": transcript(), "template_id": "arbitrary-filter",
                })
                invalid_transcript = client.post("/video/subtitles", json={
                    "transcription": {"duration": 0, "segments": []},
                })
        self.assertEqual(invalid_template.status_code, 422)
        self.assertEqual(invalid_transcript.status_code, 422)

    def test_background_render_uses_owned_output_and_returns_render_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source.mp4"
            source.write_bytes(b"synthetic media placeholder")

            def fake_render(_input, output, start, end, _transcript, **kwargs):
                Path(output).write_bytes(b"synthetic rendered output")
                kwargs["on_published"](Path(output).stat())
                return None

            patches = (
                patch("app.main.check_media_tools", return_value={"ffmpeg": "test", "ffprobe": "test"}),
                patch("app.main._resolve_input", return_value=source),
                patch("app.main.get_video_duration", return_value=12.0),
                patch("app.main.render_prepared_vertical_clip", side_effect=fake_render),
                patch.object(main, "CLIPS_DIR", Path(temp_dir) / "clips"),
            )
            with patches[0], patches[1], patches[2], patches[3], patches[4]:
                with TestClient(main.app) as client:
                    response = client.post("/jobs/renders", json={
                        "input_path": str(source),
                        "clip_start": 1,
                        "clip_end": 7,
                        "transcription": transcript(),
                        "template_id": "bold",
                    })
                    self.assertEqual(response.status_code, 202, response.text)
                    submitted = response.json()
                    self.assertEqual(submitted["metadata"]["width"], 720)
                    self.assertEqual(submitted["metadata"]["height"], 1280)
                    self.assertEqual(submitted["metadata"]["subtitles"]["mode"], "word")
                    self.assertEqual(submitted["metadata"]["template"]["id"], "bold")
                    for _ in range(100):
                        status = client.get(f"/jobs/{submitted['job_id']}").json()
                        if status["status"] in {"completed", "failed"}:
                            break
                        time.sleep(0.01)
                    self.assertEqual(status["status"], "completed", status)
                    self.assertRegex(status["output_filename"], r"^[0-9a-f]{32}\.mp4$")
                    listed = client.get("/clips").json()
                    self.assertEqual(listed["total"], 1)
                    self.assertEqual(listed["clips"][0]["filename"], status["output_filename"])

    def test_render_validation_rejects_bad_clip_interval_before_queueing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source.mp4"
            source.write_bytes(b"synthetic")
            with patch("app.main.check_media_tools", return_value={"ffmpeg": "test", "ffprobe": "test"}):
                with patch("app.main._resolve_input", return_value=source):
                    with patch("app.main.get_video_duration", return_value=10.0):
                        with TestClient(main.app) as client:
                            response = client.post("/jobs/renders", json={
                                "input_path": str(source),
                                "clip_start": 9,
                                "clip_end": 11,
                                "transcription": transcript(),
                            })
            self.assertEqual(response.status_code, 422)
            with main.media_resource_limiter.try_acquire() as acquired:
                self.assertTrue(acquired)

    def test_failed_background_render_releases_permit_and_leaves_no_owned_output(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source.mp4"
            source.write_bytes(b"synthetic")

            def fail_render(*_args, **_kwargs):
                raise RuntimeError("private ffmpeg details")

            with patch("app.main.check_media_tools", return_value={"ffmpeg": "test", "ffprobe": "test"}):
                with patch("app.main._resolve_input", return_value=source):
                    with patch("app.main.get_video_duration", return_value=12.0):
                        with patch("app.main.render_prepared_vertical_clip", side_effect=fail_render):
                            with patch.object(main, "CLIPS_DIR", Path(temp_dir) / "clips"):
                                with TestClient(main.app) as client:
                                    response = client.post("/jobs/renders", json={
                                        "input_path": str(source),
                                        "clip_start": 1,
                                        "clip_end": 7,
                                        "transcription": transcript(),
                                    })
                                    self.assertEqual(response.status_code, 202)
                                    job_id = response.json()["job_id"]
                                    for _ in range(100):
                                        status = client.get(f"/jobs/{job_id}").json()
                                        if status["status"] in {"completed", "failed"}:
                                            break
                                        time.sleep(0.01)
                                    self.assertEqual(status["status"], "failed")
                                    self.assertEqual(status["error"], "Subtitle video rendering failed.")
                                    self.assertEqual(client.get("/clips").json()["total"], 0)
            with main.media_resource_limiter.try_acquire() as acquired:
                self.assertTrue(acquired)


if __name__ == "__main__":
    unittest.main()
