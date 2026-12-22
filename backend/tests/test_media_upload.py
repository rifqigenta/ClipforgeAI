import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.main as main
from app.services.video_service import has_video_stream


class VideoStreamProbeTests(unittest.TestCase):
    def test_detects_video_and_non_video_containers(self):
        with patch("app.services.video_service._run", return_value='{"streams":[{"codec_type":"video"}]}'):
            self.assertTrue(has_video_stream("synthetic.mp4"))
        with patch("app.services.video_service._run", return_value='{"streams":[]}'):
            self.assertFalse(has_video_stream("synthetic.mp4"))

    def test_rejects_malformed_probe_response(self):
        with patch("app.services.video_service._run", return_value='{"streams":null}'):
            with self.assertRaisesRegex(RuntimeError, "Could not inspect video streams"):
                has_video_stream("synthetic.mp4")


class MediaUploadTests(unittest.TestCase):
    def test_source_quality_info_is_derived_from_probe_and_limited_to_managed_media(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "media"
            workspace.mkdir()
            (workspace / "source.mp4").write_bytes(b"synthetic video")
            facts = {
                "format": {"duration": "12.5", "bit_rate": "2500000"},
                "streams": [
                    {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080},
                    {"codec_type": "audio", "codec_name": "aac"},
                ],
            }
            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}), \
                    patch("app.main.get_video_info", return_value=facts):
                with TestClient(main.app) as client:
                    response = client.get("/media/source.mp4/info")
                    traversal = client.get("/media/%2e%2e%2fprivate.mp4/info")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "width": 1920, "height": 1080, "video_codec": "h264", "audio_codec": "aac",
            "bitrate": 2_500_000, "duration_seconds": 12.5, "quality_source": "original_managed_media",
        })
        self.assertNotEqual(traversal.status_code, 200)

    def test_youtube_url_import_is_rejected_with_supported_api_limitation(self):
        with TestClient(main.app) as client:
            response = client.post("/media/import-url", json={"url": "https://youtu.be/dQw4w9WgXcQ"})
            invalid = client.post("/media/import-url", json={"url": "http://example.com/video.mp4"})
        self.assertEqual(response.status_code, 422)
        self.assertIn("official API", response.json()["detail"])
        self.assertEqual(invalid.status_code, 422)

    def test_upload_streams_to_workspace_and_returns_only_relative_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "media"
            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                with patch("app.main.get_video_duration", return_value=42.5):
                    with patch("app.main.has_video_stream", return_value=True):
                        with TestClient(main.app) as client:
                            response = client.post(
                                "/media",
                                content=b"synthetic video bytes",
                                headers={
                                    "Content-Type": "application/octet-stream",
                                    "X-Filename": "Episode%20one.mp4",
                                },
                            )

            self.assertEqual(response.status_code, 201)
            self.assertEqual(
                response.json(),
                {"input_path": "Episode one.mp4", "size_bytes": len(b"synthetic video bytes")},
            )
            self.assertEqual((workspace / "Episode one.mp4").read_bytes(), b"synthetic video bytes")
            self.assertNotIn(temp_dir, response.text)
            self.assertEqual(list(workspace.glob(".clipforge-upload-*.partial")), [])
            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                with TestClient(main.app) as client:
                    sources = client.get("/media/sources").json()["sources"]
            self.assertEqual(sources[0]["filename"], "Episode one.mp4")
            self.assertEqual(sources[0]["duration_seconds"], 42.5)

    def test_uploaded_managed_source_is_accepted_by_transcription_route(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "media"
            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                with patch("app.main.get_video_duration", return_value=3.0), patch("app.main.has_video_stream", return_value=True):
                    with patch("app.main.transcribe_audio", return_value={"language": "en", "duration": 3.0, "segments": []}) as transcribe:
                        with TestClient(main.app) as client:
                            upload = client.post("/media", content=b"synthetic video", headers={"X-Filename": "source.mp4"})
                            response = client.post("/video/transcribe", json={"input_path": "source.mp4"})
                            self.assertEqual(response.status_code, 202)
                            status_url = f"/video/transcribe/{response.json()['job_id']}"
                            deadline = time.monotonic() + 2
                            while time.monotonic() < deadline:
                                status = client.get(status_url).json()
                                if status["status"] in {"completed", "failed"}:
                                    break
                                time.sleep(0.01)
                            result = client.get(status_url + "/result")

        self.assertEqual(upload.status_code, 201)
        self.assertEqual(status["status"], "completed")
        self.assertEqual(result.json()["duration"], 3.0)
        self.assertEqual(transcribe.call_args.args[0], str(workspace / "source.mp4"))

    def test_catalog_failure_removes_published_source_and_temporary_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "media"
            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                with patch("app.main.get_video_duration", return_value=3.0), patch("app.main.has_video_stream", return_value=True):
                    with patch.object(main.managed_media_catalog, "register", side_effect=OSError("catalog unavailable")):
                        with TestClient(main.app) as client:
                            response = client.post("/media", content=b"synthetic video", headers={"X-Filename": "source.mp4"})

        self.assertEqual(response.status_code, 500)
        self.assertFalse((workspace / "source.mp4").exists())
        self.assertEqual(list(workspace.glob(".clipforge-upload-*.partial")), [])

    def test_direct_download_is_registered_and_available_to_transcription(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "media"

            def fake_download(url, target_workspace, **_kwargs):
                self.assertEqual(url, "https://media.example/video.mp4")
                target_workspace.mkdir(parents=True, exist_ok=True)
                (target_workspace / "downloaded.mp4").write_bytes(b"synthetic video")
                return {
                    "filename": "downloaded.mp4", "title": "Authorized video", "duration_seconds": 8.0,
                    "size_bytes": 15, "source_url": "https://media.example/video.mp4",
                }

            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                with patch("app.main.download_video", side_effect=fake_download), patch("app.main.transcribe_audio", return_value={"language": "en", "duration": 8.0, "segments": []}):
                    with TestClient(main.app) as client:
                        downloaded = client.post("/media/import-url", json={"url": "https://media.example/video.mp4"})
                        listed = client.get("/media/sources")
                        transcription = client.post("/video/transcribe", json={"input_path": "downloaded.mp4"})
                        status_url = f"/video/transcribe/{transcription.json()['job_id']}"
                        deadline = time.monotonic() + 2
                        while time.monotonic() < deadline:
                            transcription_status = client.get(status_url).json()
                            if transcription_status["status"] in {"completed", "failed"}:
                                break
                            time.sleep(0.01)
                        transcription_result = client.get(status_url + "/result")

        self.assertEqual(downloaded.status_code, 201, downloaded.text)
        self.assertEqual(downloaded.json()["source_type"], "direct_download")
        self.assertEqual(listed.json()["sources"][0]["title"], "Authorized video")
        self.assertEqual(transcription.status_code, 202)
        self.assertEqual(transcription_status["status"], "completed")
        self.assertEqual(transcription_result.json()["duration"], 8.0)

    def test_url_import_request_body_is_bounded_before_download(self):
        with patch("app.main.download_video") as download:
            with TestClient(main.app) as client:
                response = client.post("/media/import-url", json={"url": f"https://media.example/{'a' * 5000}.mp4"})
        self.assertEqual(response.status_code, 413)
        download.assert_not_called()

    def test_rejects_unsupported_extension_before_writing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "media"
            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                with TestClient(main.app) as client:
                    response = client.post(
                        "/media",
                        content=b"not a video",
                        headers={"X-Filename": "notes.txt"},
                    )

            self.assertEqual(response.status_code, 415)
            self.assertFalse(workspace.exists())

    def test_rejects_path_filenames(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "media"
            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                with TestClient(main.app) as client:
                    response = client.post(
                        "/media",
                        content=b"video",
                        headers={"X-Filename": "..%5Coutside.mp4"},
                    )

            self.assertEqual(response.status_code, 422)
            self.assertFalse(workspace.exists())

    def test_rejects_oversized_chunked_body_and_removes_temporary_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "media"
            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                with patch("app.main.MAX_MEDIA_UPLOAD_BYTES", 5):
                    with TestClient(main.app) as client:
                        response = client.post(
                            "/media",
                            content=iter([b"1234", b"56"]),
                            headers={"X-Filename": "sample.mp4"},
                        )

            self.assertEqual(response.status_code, 413)
            self.assertEqual(list(workspace.glob(".clipforge-upload-*.partial")), [])
            self.assertFalse((workspace / "sample.mp4").exists())

    def test_rejects_empty_and_unreadable_uploads_without_publishing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "media"
            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                with patch("app.main.get_video_duration", side_effect=RuntimeError("probe failed")):
                    with TestClient(main.app) as client:
                        empty = client.post("/media", content=b"", headers={"X-Filename": "empty.mp4"})
                        unreadable = client.post("/media", content=b"not media", headers={"X-Filename": "bad.mp4"})

            self.assertEqual(empty.status_code, 422)
            self.assertEqual(unreadable.status_code, 422)
            self.assertEqual(list(workspace.glob("*.mp4")), [])
            self.assertEqual(list(workspace.glob(".clipforge-upload-*.partial")), [])

    def test_rejects_container_without_video_stream(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "media"
            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                with patch("app.main.get_video_duration", return_value=42.5):
                    with patch("app.main.has_video_stream", return_value=False):
                        with TestClient(main.app) as client:
                            response = client.post("/media", content=b"audio only", headers={"X-Filename": "audio.mp4"})

            self.assertEqual(response.status_code, 422)
            self.assertFalse((workspace / "audio.mp4").exists())
            self.assertEqual(list(workspace.glob(".clipforge-upload-*.partial")), [])

    def test_duplicate_name_does_not_overwrite_existing_media(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "media"
            workspace.mkdir()
            source = workspace / "same.mp4"
            source.write_bytes(b"original")
            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                with TestClient(main.app) as client:
                    response = client.post("/media", content=b"replacement", headers={"X-Filename": "same.mp4"})

            self.assertEqual(response.status_code, 409)
            self.assertEqual(source.read_bytes(), b"original")


if __name__ == "__main__":
    unittest.main()
