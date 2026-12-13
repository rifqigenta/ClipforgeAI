import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from pydantic import ValidationError

import app.main as main
from app.services.media_paths import MediaPathOutsideWorkspace, resolve_media_path
from app.services.video_service import _run, create_clip, get_video_duration


class MediaPathTests(unittest.TestCase):
    def test_resolves_media_inside_configured_workspace(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "media"
            workspace.mkdir()
            media_file = workspace / "input.mp4"
            media_file.write_bytes(b"test fixture, not a real video")

            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                self.assertEqual(resolve_media_path("input.mp4"), media_file.resolve())

    def test_creates_missing_configured_workspace(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "not-created-yet"
            with patch("app.services.media_paths.get_media_workspace", return_value=workspace):
                with self.assertRaises(FileNotFoundError):
                    resolve_media_path("missing.mp4")
            self.assertTrue(workspace.is_dir())

    def test_rejects_symlink_escape_when_supported(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "media"
            workspace.mkdir()
            outside_file = Path(temp_dir) / "outside.mp4"
            outside_file.write_bytes(b"not media")
            link = workspace / "link.mp4"
            try:
                link.symlink_to(outside_file)
            except (OSError, NotImplementedError) as error:
                self.skipTest(f"Symlink creation unavailable: {error}")

            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                with self.assertRaises(MediaPathOutsideWorkspace):
                    resolve_media_path("link.mp4")

    def test_rejects_path_traversal_and_hides_filesystem_path(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "media"
            workspace.mkdir()
            outside_file = Path(temp_dir) / "private.mp4"
            outside_file.write_bytes(b"not media")

            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                with self.assertRaises(MediaPathOutsideWorkspace):
                    resolve_media_path("../private.mp4")
                with self.assertRaises(HTTPException) as raised:
                    main._resolve_input(str(outside_file))

        self.assertEqual(raised.exception.status_code, 400)
        self.assertNotIn(temp_dir, raised.exception.detail)

    def test_video_info_does_not_return_source_filename(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "media"
            workspace.mkdir()
            source = workspace / "input.mp4"
            source.write_bytes(b"test fixture, not a real video")
            metadata = {"format": {"filename": str(source), "duration": "10"}}

            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                with patch("app.main.get_video_info", return_value=metadata):
                    response = main.video_info("input.mp4")

        self.assertNotIn("filename", response["format"])
        self.assertNotIn(temp_dir, str(response))


class ClipValidationTests(unittest.TestCase):
    def test_rejects_clip_interval_past_actual_media_duration(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "media"
            workspace.mkdir()
            media_file = workspace / "input.mp4"
            media_file.write_bytes(b"test fixture, not a real video")

            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                request = main.ClipRequest(
                    input_path="input.mp4", start=9, duration=2
                )
                with patch("app.main.get_video_duration", return_value=10.0):
                    with patch("app.main.create_clip") as create:
                        with self.assertRaises(HTTPException) as raised:
                            main.video_clip(request)

        self.assertEqual(raised.exception.status_code, 422)
        self.assertIn("fit within the video duration", raised.exception.detail)
        create.assert_not_called()

    def test_clip_success_returns_filename_without_local_path(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "media"
            output_dir = Path(temp_dir) / "clips"
            workspace.mkdir()
            media_file = workspace / "input.mp4"
            media_file.write_bytes(b"test fixture, not a real video")
            request = main.ClipRequest(input_path="input.mp4", start=1, duration=2)

            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                with patch.object(main, "CLIPS_DIR", output_dir):
                    with patch("app.main.get_video_duration", return_value=10.0):
                        def fake_render(_input, output, *_args, **kwargs):
                            Path(output).write_bytes(b"mock output")
                            if "on_published" in kwargs:
                                kwargs["on_published"](Path(output).stat())

                        with patch("app.main.create_clip", side_effect=fake_render):
                            response = main.video_clip(request)

        self.assertEqual(set(response), {"output"})
        self.assertEqual(Path(response["output"]).name, response["output"])
        self.assertNotIn(temp_dir, response["output"])

    def test_clip_processing_error_does_not_expose_internal_details(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "media"
            output_dir = Path(temp_dir) / "clips"
            workspace.mkdir()
            (workspace / "input.mp4").write_bytes(b"test fixture, not a real video")
            request = main.ClipRequest(input_path="input.mp4", start=1, duration=2)

            with patch.dict(os.environ, {"CLIPFORGE_MEDIA_DIR": str(workspace)}):
                with patch.object(main, "CLIPS_DIR", output_dir):
                    with patch("app.main.get_video_duration", return_value=10.0):
                        with patch(
                            "app.main.create_clip",
                            side_effect=RuntimeError("C:\\private\\source.mp4 codec failure"),
                        ):
                            with self.assertRaises(HTTPException) as raised:
                                main.video_clip(request)

        self.assertEqual(raised.exception.status_code, 500)
        self.assertEqual(raised.exception.detail, "Video clip processing failed.")
        self.assertNotIn("private", raised.exception.detail)

    def test_rejects_clip_duration_over_existing_90_second_limit(self):
        with self.assertRaises(ValueError):
            main.ClipRequest(input_path="input.mp4", start=0, duration=90.1)

    def test_rejects_non_positive_or_non_finite_start_and_duration(self):
        for invalid_duration in (0, -1, float("nan"), float("inf"), float("-inf")):
            with self.subTest(duration=invalid_duration):
                with self.assertRaises(ValidationError):
                    main.ClipRequest(
                        input_path="input.mp4", start=0, duration=invalid_duration
                    )

        for invalid_start in (-1, float("nan"), float("inf"), float("-inf")):
            with self.subTest(start=invalid_start):
                with self.assertRaises(ValidationError):
                    main.ClipRequest(input_path="input.mp4", start=invalid_start, duration=1)

    @patch("app.services.video_service._run")
    def test_missing_or_invalid_probe_duration_is_rejected(self, run):
        for output in ("", "N/A", "nan", "inf", "-inf", "-1", "0"):
            with self.subTest(output=output):
                run.return_value = output
                with self.assertRaisesRegex(RuntimeError, "Could not determine video duration"):
                    get_video_duration("unused input")


class VideoSubprocessTests(unittest.TestCase):
    @patch("app.services.video_service.subprocess.run")
    def test_successful_clip_publishes_output_and_removes_temporary_file(self, run):
        def create_output(command, **kwargs):
            Path(command[-1]).write_bytes(b"rendered test output")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        run.side_effect = create_output
        with tempfile.TemporaryDirectory() as temp_dir:
            output_file = Path(temp_dir) / "clip.mp4"

            result = create_clip("input.mp4", str(output_file), 0, 5)

            self.assertEqual(result, str(output_file))
            self.assertEqual(output_file.read_bytes(), b"rendered test output")
            self.assertEqual(list(Path(temp_dir).iterdir()), [output_file])

    @patch("app.services.video_service.subprocess.run")
    def test_timeout_is_converted_to_safe_error(self, run):
        run.side_effect = subprocess.TimeoutExpired(
            ["ffprobe", "C:\\private\\input.mp4"], timeout=15
        )

        with self.assertRaisesRegex(RuntimeError, "Media operation timed out") as raised:
            _run(["ffprobe", "C:\\private\\input.mp4"], timeout=15)

        self.assertNotIn("private", str(raised.exception))

    @patch("app.services.video_service.subprocess.run")
    def test_failed_clip_removes_subprocess_created_partial_output(self, run):
        def create_partial_then_fail(command, **kwargs):
            Path(command[-1]).write_bytes(b"new partial output")
            raise subprocess.CalledProcessError(
                1, ["ffmpeg"], stderr="C:\\private\\input.mp4: codec error"
            )

        run.side_effect = create_partial_then_fail
        with tempfile.TemporaryDirectory() as temp_dir:
            output_file = Path(temp_dir) / "new.mp4"

            with self.assertRaisesRegex(RuntimeError, "Media operation failed") as raised:
                create_clip("input.mp4", str(output_file), 0, 5)

            self.assertFalse(output_file.exists())
            self.assertEqual(list(Path(temp_dir).iterdir()), [])
            self.assertNotIn("private", str(raised.exception))

        self.assertEqual(run.call_args.kwargs["timeout"], 300)

    @patch("app.services.video_service.subprocess.run")
    def test_timeout_removes_partial_output(self, run):
        def create_partial_then_timeout(command, **kwargs):
            Path(command[-1]).write_bytes(b"timed out partial output")
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        run.side_effect = create_partial_then_timeout
        with tempfile.TemporaryDirectory() as temp_dir:
            output_file = Path(temp_dir) / "clip.mp4"
            with self.assertRaisesRegex(RuntimeError, "Media operation timed out"):
                create_clip("input.mp4", str(output_file), 0, 5)
            self.assertEqual(list(Path(temp_dir).iterdir()), [])

    @patch("app.services.video_service.subprocess.run")
    def test_unexpected_exception_removes_partial_output(self, run):
        def create_partial_then_raise(command, **kwargs):
            Path(command[-1]).write_bytes(b"unexpected partial output")
            raise ValueError("mock unexpected failure")

        run.side_effect = create_partial_then_raise
        with tempfile.TemporaryDirectory() as temp_dir:
            output_file = Path(temp_dir) / "clip.mp4"
            with self.assertRaisesRegex(RuntimeError, "Media operation failed"):
                create_clip("input.mp4", str(output_file), 0, 5)
            self.assertEqual(list(Path(temp_dir).iterdir()), [])

    @patch("app.services.video_service.subprocess.run")
    def test_existing_output_target_is_not_overwritten(self, run):
        with tempfile.TemporaryDirectory() as temp_dir:
            output_file = Path(temp_dir) / "clip.mp4"
            output_file.write_bytes(b"keep this file")

            with self.assertRaisesRegex(RuntimeError, "Output file already exists"):
                create_clip("input.mp4", str(output_file), 0, 5)

            self.assertEqual(output_file.read_bytes(), b"keep this file")
            run.assert_not_called()
