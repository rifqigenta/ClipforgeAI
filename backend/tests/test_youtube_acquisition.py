import subprocess
import tempfile
import unittest
import os
from pathlib import Path
from unittest.mock import patch

from app.services.media_download_service import MediaDownloadError
from app.services.youtube_acquisition import acquire_youtube_video

VIDEO_ID = "dQw4w9WgXcQ"


class YouTubeAcquisitionTests(unittest.TestCase):
    def acquire(self, directory, *, maximum_bytes=100, has_video=True):
        return acquire_youtube_video(
            f"https://youtu.be/{VIDEO_ID}", Path(directory), maximum_bytes=maximum_bytes,
            get_video_duration=lambda _: 12.0, has_video_stream=lambda _: has_video,
        )

    def test_validates_url_before_starting_downloader(self):
        with patch("app.services.youtube_acquisition._downloader_command") as command:
            with self.assertRaises(MediaDownloadError) as caught:
                acquire_youtube_video("https://evil.example/video", Path(tempfile.gettempdir()), maximum_bytes=100, get_video_duration=lambda _: 1, has_video_stream=lambda _: True)
        self.assertEqual(caught.exception.status_code, 422)
        command.assert_not_called()

    def test_runs_go_cli_non_interactively_and_publishes_ffprobe_validated_video(self):
        with tempfile.TemporaryDirectory() as directory:
            def run(args, **kwargs):
                out_dir = Path(args[args.index("-out") + 1])
                (out_dir / "Authorized source [dQw4w9WgXcQ].mp4").write_bytes(b"synthetic video")
                self.assertEqual(args[1], "-url")
                self.assertEqual(args[2], f"https://www.youtube.com/watch?v={VIDEO_ID}")
                self.assertEqual(args[args.index("-j") + 1], "1")
                self.assertEqual(kwargs["timeout"], 600)
                return subprocess.CompletedProcess(args, 0, "", "")

            with patch("app.services.youtube_acquisition._downloader_command", return_value="C:/tools/ytdl.exe"), patch("app.services.youtube_acquisition.subprocess.run", side_effect=run) as invoke:
                result = self.acquire(directory)
            self.assertEqual((Path(directory) / result["filename"]).read_bytes(), b"synthetic video")
            self.assertEqual(result["title"], "Authorized source")
            self.assertEqual(result["duration_seconds"], 12.0)
            self.assertEqual(result["source_url"], f"https://www.youtube.com/watch?v={VIDEO_ID}")
            self.assertFalse(list(Path(directory).glob(".clipforge-youtube-*")))
            invoke.assert_called_once()

    def test_rejects_failed_process_oversize_and_invalid_video_without_publish(self):
        with tempfile.TemporaryDirectory() as directory, patch("app.services.youtube_acquisition._downloader_command", return_value="ytdl"), patch("app.services.youtube_acquisition.subprocess.run", return_value=subprocess.CompletedProcess([], 1, "", "download failed")):
            with self.assertRaisesRegex(MediaDownloadError, "could not acquire"):
                self.acquire(directory)
            self.assertEqual(list(Path(directory).glob("*.mp4")), [])

        def produce(args, **kwargs):
            (Path(args[args.index("-out") + 1]) / "source.mp4").write_bytes(b"synthetic video")
            return subprocess.CompletedProcess(args, 0, "", "")

        with tempfile.TemporaryDirectory() as directory, patch("app.services.youtube_acquisition._downloader_command", return_value="ytdl"), patch("app.services.youtube_acquisition.subprocess.run", side_effect=produce):
            with self.assertRaisesRegex(MediaDownloadError, "size limit"):
                self.acquire(directory, maximum_bytes=4)
            self.assertEqual(list(Path(directory).glob("*.mp4")), [])
        with tempfile.TemporaryDirectory() as directory, patch("app.services.youtube_acquisition._downloader_command", return_value="ytdl"), patch("app.services.youtube_acquisition.subprocess.run", side_effect=produce):
            with self.assertRaisesRegex(MediaDownloadError, "video stream"):
                self.acquire(directory, has_video=False)
            self.assertEqual(list(Path(directory).glob("*.mp4")), [])

    def test_maps_timeout_and_missing_executable(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"CLIPFORGE_YTDL_EXECUTABLE": "test-ytdl"}), patch("app.services.youtube_acquisition._downloader_command", return_value="test-ytdl"), patch("app.services.youtube_acquisition.subprocess.run", side_effect=subprocess.TimeoutExpired("test-ytdl", 600)):
            with self.assertRaisesRegex(MediaDownloadError, "10 minute"):
                self.acquire(directory)
        # Exercise the real resolver while isolating both the environment and PATH.
        # The previous test accidentally used the host's resolved `ytdl`, so it
        # tested a subprocess failure instead of the missing-executable branch.
        with patch.dict(os.environ, {"CLIPFORGE_YTDL_EXECUTABLE": "clipforge-test-missing-ytdl"}), patch("app.services.youtube_acquisition.shutil.which", return_value=None) as which, patch("app.services.youtube_acquisition.Path.is_file", return_value=False) as is_file, patch("app.services.youtube_acquisition.subprocess.run") as invoke:
            with self.assertRaisesRegex(MediaDownloadError, "Go downloader executable was not found") as caught:
                self.acquire(tempfile.gettempdir())
            self.assertEqual(caught.exception.status_code, 503)
            which.assert_called_once_with("clipforge-test-missing-ytdl")
            is_file.assert_not_called()
            invoke.assert_not_called()

    def test_absolute_executable_missing_is_checked_without_path_lookup(self):
        from app.services.youtube_acquisition import _downloader_command

        executable = "C:/clipforge-test/missing-ytdl.exe"
        with patch.dict(os.environ, {"CLIPFORGE_YTDL_EXECUTABLE": executable}), patch("app.services.youtube_acquisition.shutil.which") as which, patch("app.services.youtube_acquisition.Path.is_file", return_value=False):
            with self.assertRaisesRegex(MediaDownloadError, "Go downloader executable was not found"):
                _downloader_command()
            which.assert_not_called()


if __name__ == "__main__":
    unittest.main()
