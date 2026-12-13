import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.services.clip_storage import ClipOutputStore
from app.services.render_service import render_vertical_clip
from app.services.subtitle_service import prepare_subtitles
from app.services.video_service import (
    DEFAULT_MAX_RENDER_SIZE_MB,
    MAX_RENDER_OUTPUT_BYTES,
    RENDER_SIZE_LIMIT_ENV,
    _configured_render_size_limit,
    _escape_filter_path,
    create_clip,
)


def sample_transcript():
    return {
        "duration": 5,
        "segments": [{
            "start": 0.5,
            "end": 2.5,
            "text": "A word, then another!",
            "words": [
                {"start": 0.5, "end": 0.9, "word": "A"},
                {"start": 1.0, "end": 1.3, "word": "word,"},
                {"start": 1.4, "end": 1.7, "word": "then"},
                {"start": 1.8, "end": 2.3, "word": "another!"},
            ],
        }],
    }


class VideoSubtitleCommandTests(unittest.TestCase):
    @patch("app.services.video_service.subprocess.run")
    def test_subtitle_filter_follows_aspect_preserving_vertical_crop(self, run):
        def produce_output(command, **_kwargs):
            Path(command[-1]).write_bytes(b"mock mp4")
            return subprocess.CompletedProcess(command, 0, "", "")

        run.side_effect = produce_output
        with tempfile.TemporaryDirectory(prefix="clip forge,") as temp_dir:
            subtitle = Path(temp_dir) / "captions [v1].ass"
            subtitle.write_text("mock ASS", encoding="utf-8")
            output = Path(temp_dir) / "render.mp4"
            published = []
            create_clip(
                "source.mp4", str(output), 2, 8, vertical=True,
                on_published=published.append, subtitle_path=str(subtitle),
            )

            command = run.call_args.args[0]
            filter_value = command[command.index("-vf") + 1]
            self.assertIn(
                "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,subtitles=filename=",
                filter_value,
            )
            self.assertIn(r"\,", filter_value)
            self.assertIn(r"\[", filter_value)
            self.assertEqual(run.call_args.kwargs["timeout"], 300)
            self.assertEqual(len(published), 1)
            self.assertEqual(output.read_bytes(), b"mock mp4")
            self.assertNotIn("shell", run.call_args.kwargs)

    def test_windows_filter_paths_escape_drive_quotes_and_filter_metacharacters(self):
        cases = (
            (r"C:\clips\out.ass", r"C\:/clips/out.ass"),
            (r"C:\clips\with space\caption.ass", r"C\:/clips/with space/caption.ass"),
            (r"C:\clips\O'Brien.ass", r"C\:/clips/O\'Brien.ass"),
            (r"C:\clips\part:two.ass", r"C\:/clips/part\:two.ass"),
            (r"C:\clips\a,b[x];tail.ass", r"C\:/clips/a\,b\[x\]\;tail.ass"),
        )
        for raw_path, expected in cases:
            with self.subTest(raw_path=raw_path):
                with patch(
                    "app.services.video_service.Path.resolve",
                    return_value=Path(raw_path),
                ):
                    self.assertEqual(_escape_filter_path(raw_path), expected)

    def test_render_size_limit_configuration_is_bounded_and_defaults_to_512_mib(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(_configured_render_size_limit(), DEFAULT_MAX_RENDER_SIZE_MB * 1024 * 1024)
        with patch.dict("os.environ", {RENDER_SIZE_LIMIT_ENV: "64"}):
            self.assertEqual(_configured_render_size_limit(), 64 * 1024 * 1024)
        for value in ("invalid", "0", "8193"):
            with patch.dict("os.environ", {RENDER_SIZE_LIMIT_ENV: value}):
                with self.subTest(value=value), self.assertRaises(RuntimeError):
                    _configured_render_size_limit()

    def test_exceeding_size_limit_terminates_ffmpeg_and_never_publishes_output(self):
        state = {"terminated": False, "waited": False, "written": False}

        class FakeProcess:
            returncode = None

            def __init__(self, command, **_kwargs):
                self.output_path = Path(command[-1])

            def poll(self):
                if not state["written"]:
                    self.output_path.write_bytes(b"oversized")
                    state["written"] = True
                return self.returncode

            def terminate(self):
                state["terminated"] = True
                self.returncode = -15

            def wait(self, timeout=None):
                state["waited"] = True
                return self.returncode

            def kill(self):
                self.returncode = -9

        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "render.mp4"
            published = []
            with patch("app.services.video_service.MAX_RENDER_OUTPUT_BYTES", 4):
                with patch("app.services.video_service.subprocess.Popen", FakeProcess):
                    with self.assertRaisesRegex(RuntimeError, "configured size limit"):
                        create_clip(
                            "source.mp4", str(output), 0, 4,
                            on_published=published.append,
                            max_output_bytes=4,
                        )
            self.assertTrue(state["terminated"])
            self.assertTrue(state["waited"])
            self.assertFalse(output.exists())
            self.assertEqual(published, [])
            self.assertEqual(list(Path(temp_dir).iterdir()), [])

    def test_size_limit_kills_ffmpeg_if_graceful_termination_times_out(self):
        state = {"terminated": False, "killed": False, "wait_count": 0, "written": False}

        class StubbornProcess:
            returncode = None

            def __init__(self, command, **_kwargs):
                self.output_path = Path(command[-1])

            def poll(self):
                if not state["written"]:
                    self.output_path.write_bytes(b"too large")
                    state["written"] = True
                return self.returncode

            def terminate(self):
                state["terminated"] = True

            def wait(self, timeout=None):
                state["wait_count"] += 1
                if timeout is not None:
                    raise subprocess.TimeoutExpired("ffmpeg", timeout)
                return self.returncode

            def kill(self):
                state["killed"] = True
                self.returncode = -9

        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "render.mp4"
            with patch("app.services.video_service.subprocess.Popen", StubbornProcess):
                with self.assertRaisesRegex(RuntimeError, "configured size limit"):
                    create_clip("source.mp4", str(output), 0, 4, max_output_bytes=4)
            self.assertTrue(state["terminated"])
            self.assertTrue(state["killed"])
            self.assertEqual(state["wait_count"], 2)
            self.assertFalse(output.exists())
            self.assertEqual(list(Path(temp_dir).iterdir()), [])

    @patch("app.services.video_service.subprocess.run")
    def test_subtitle_render_timeout_removes_temp_output_without_publishing(self, run):
        def timeout(command, **kwargs):
            Path(command[-1]).write_bytes(b"partial")
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        run.side_effect = timeout
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "render.mp4"
            subtitle = Path(temp_dir) / "captions.ass"
            subtitle.write_text("ASS", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                create_clip("source.mp4", str(output), 0, 4, subtitle_path=str(subtitle))
            self.assertFalse(output.exists())
            self.assertEqual(list(Path(temp_dir).glob("*.partial.mp4")), [])

    @patch("app.services.video_service.subprocess.run", side_effect=FileNotFoundError("ffmpeg"))
    def test_missing_ffmpeg_for_subtitle_render_is_reported_without_output(self, _run):
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "render.mp4"
            subtitle = Path(temp_dir) / "captions.ass"
            subtitle.write_text("ASS", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "tool is unavailable"):
                create_clip("source.mp4", str(output), 0, 4, subtitle_path=str(subtitle))
            self.assertFalse(output.exists())
            self.assertEqual(list(Path(temp_dir).glob("*.partial.mp4")), [])


class RenderServiceIntegrationTests(unittest.TestCase):
    def test_render_writes_ass_and_registers_only_published_output(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ClipOutputStore(Path(temp_dir) / "clips")
            captured = {}

            def fake_create_clip(source, output, start, duration, **kwargs):
                subtitle_file = Path(kwargs["subtitle_path"])
                captured["ass"] = subtitle_file.read_text(encoding="utf-8")
                captured["args"] = (source, start, duration, kwargs["vertical"])
                captured["max_output_bytes"] = kwargs["max_output_bytes"]
                Path(output).write_bytes(b"rendered mp4")
                kwargs["on_published"](Path(output).stat())
                return output

            with patch("app.services.render_service.create_clip", side_effect=fake_create_clip):
                with store.writing() as output:
                    document = render_vertical_clip(
                        "safe-source.mp4",
                        str(output),
                        1,
                        4,
                        sample_transcript(),
                        template_id="highlight",
                        on_published=lambda info: store.record_published_identity(output.name, info),
                    )

            self.assertEqual(captured["args"], ("safe-source.mp4", 1, 3, True))
            self.assertEqual(captured["max_output_bytes"], MAX_RENDER_OUTPUT_BYTES)
            self.assertIn("[Events]", captured["ass"])
            self.assertIn(r"\c&H00FFD700&", captured["ass"])
            self.assertEqual(document.mode, "word")
            self.assertEqual(store.list_clips()["total"], 1)
            self.assertTrue(store.contains(output.name))

    def test_bad_transcription_fails_before_renderer_is_called(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "clip.mp4"
            with patch("app.services.render_service.create_clip") as create:
                with self.assertRaises(ValueError):
                    render_vertical_clip(
                        "source.mp4", str(output), 0, 3,
                        {"duration": 0, "segments": []},
                    )
            create.assert_not_called()


if __name__ == "__main__":
    unittest.main()
