import json
import unittest
from unittest.mock import Mock, call, patch

import app.main as main
import app.services.transcription_service as transcription_service
from app.services.runtime_checks import check_media_tools


class RuntimeCheckTests(unittest.TestCase):
    @patch("app.services.runtime_checks.subprocess.run")
    @patch("app.services.runtime_checks.shutil.which")
    def test_reports_versions_when_both_tools_are_available(self, which, run):
        which.side_effect = lambda name: f"C:\\ffmpeg\\{name}.exe"
        run.side_effect = [
            Mock(stdout="ffmpeg version test-build\n"),
            Mock(stdout="ffprobe version test-build\n"),
        ]

        versions = check_media_tools()

        self.assertEqual(
            versions,
            {
                "ffmpeg": "ffmpeg version test-build",
                "ffprobe": "ffprobe version test-build",
            },
        )
        self.assertEqual(
            run.call_args_list,
            [
                call(
                    ["C:\\ffmpeg\\ffmpeg.exe", "-version"],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=5,
                ),
                call(
                    ["C:\\ffmpeg\\ffprobe.exe", "-version"],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=5,
                ),
            ],
        )

    @patch("app.services.runtime_checks.subprocess.run")
    @patch("app.services.runtime_checks.shutil.which")
    def test_missing_tool_has_actionable_error(self, which, run):
        which.side_effect = lambda name: None if name == "ffprobe" else "C:\\ffmpeg\\ffmpeg.exe"

        with self.assertRaisesRegex(RuntimeError, "PATH: ffprobe") as raised:
            check_media_tools()

        self.assertIn("Install FFmpeg", str(raised.exception))
        run.assert_not_called()


class ApplicationStartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_checks_available_media_tools(self):
        versions = {
            "ffmpeg": "ffmpeg version test-build",
            "ffprobe": "ffprobe version test-build",
        }
        with patch("app.main.check_media_tools", return_value=versions) as check:
            async with main.app.router.lifespan_context(main.app):
                check.assert_called_once_with()

    async def test_startup_warns_and_continues_when_tool_is_unavailable(self):
        with patch(
            "app.main.check_media_tools",
            side_effect=RuntimeError("Required media tool not found on PATH"),
        ) as check:
            with self.assertLogs("app.main", level="WARNING") as captured:
                async with main.app.router.lifespan_context(main.app):
                    check.assert_called_once_with()

        self.assertIn("event=media_tools_unavailable", captured.output[0])
        self.assertIn("PATH", captured.output[0])

    def test_importing_app_does_not_initialize_whisper(self):
        self.assertIsNotNone(main.app)
        self.assertIsNone(transcription_service._model)


class HealthEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_health_returns_healthy_status(self):
        messages = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/health",
            "raw_path": b"/health",
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"testserver")],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
        }

        await main.app(scope, receive, send)

        start = next(message for message in messages if message["type"] == "http.response.start")
        body = next(message for message in messages if message["type"] == "http.response.body")
        self.assertEqual(start["status"], 200)
        self.assertEqual(json.loads(body["body"]), {"status": "healthy"})
