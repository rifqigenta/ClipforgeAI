import os
import tempfile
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
