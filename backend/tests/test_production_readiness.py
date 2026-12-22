import os
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.main as main
import app.services.transcription_service as transcription_service


class WhisperConfigurationTests(unittest.TestCase):
    def _construct_model(self, environment, cpu_count):
        with patch.dict(os.environ, environment, clear=True):
            with patch.object(transcription_service, "_model", None):
                with patch.object(transcription_service, "WhisperModel") as constructor:
                    with patch.object(transcription_service.os, "cpu_count", return_value=cpu_count):
                        model = transcription_service.get_model()
        return model, constructor

    def test_default_model_uses_a_four_thread_cap_on_high_core_count_hosts(self):
        model, constructor = self._construct_model({}, 128)
        self.assertIs(model, constructor.return_value)
        constructor.assert_called_once_with(
            "small", device="cpu", compute_type="int8", cpu_threads=4,
        )

    def test_model_and_thread_count_are_configurable(self):
        _, constructor = self._construct_model(
            {"WHISPER_MODEL": "base", "WHISPER_CPU_THREADS": "2"}, 16,
        )
        constructor.assert_called_once_with(
            "base", device="cpu", compute_type="int8", cpu_threads=2,
        )

    def test_default_thread_count_respects_small_available_cpu_count(self):
        _, constructor = self._construct_model({}, 2)
        self.assertEqual(constructor.call_args.kwargs["cpu_threads"], 2)

    def test_invalid_model_or_thread_configuration_fails_before_model_initialization(self):
        for environment in (
            {"WHISPER_MODEL": "   "},
            {"WHISPER_CPU_THREADS": "0"},
            {"WHISPER_CPU_THREADS": "33"},
            {"WHISPER_CPU_THREADS": "many"},
        ):
            with self.subTest(environment=environment):
                with patch.dict(os.environ, environment, clear=True):
                    with patch.object(transcription_service, "_model", None):
                        with patch.object(transcription_service, "WhisperModel") as constructor:
                            with self.assertRaises(RuntimeError):
                                transcription_service.get_model()
                constructor.assert_not_called()

    def test_startup_configuration_validation_does_not_initialize_model(self):
        with patch.dict(os.environ, {"WHISPER_CPU_THREADS": "3"}, clear=True):
            with patch.object(transcription_service, "_model", None):
                with patch.object(transcription_service, "WhisperModel") as constructor:
                    self.assertEqual(transcription_service.validate_transcription_config(), 3)
        constructor.assert_not_called()


class RequestHardeningTests(unittest.TestCase):
    def test_transcription_rejects_excessive_hotwords_before_processing(self):
        with patch("app.main.check_media_tools", return_value={"ffmpeg": "test", "ffprobe": "test"}):
            with TestClient(main.app) as client:
                response = client.post("/video/transcribe", json={
                    "input_path": "input.mp4",
                    "hotwords": "x" * 501,
                })
        self.assertEqual(response.status_code, 422)

    def test_transcription_failure_log_omits_exception_text_and_media_path(self):
        private_path = Path("C:/private/media/video.mp4")
        with patch("app.main._resolve_input", return_value=private_path):
            with patch("app.main.transcribe_audio", side_effect=RuntimeError("failed at C:/private/media/video.mp4")):
                with self.assertLogs("app.services.job_manager", level="ERROR") as captured:
                    with TestClient(main.app) as client:
                        submitted = client.post("/video/transcribe", json={"input_path": "video.mp4"})
                        self.assertEqual(submitted.status_code, 202)
                        status_url = f"/video/transcribe/{submitted.json()['job_id']}"
                        deadline = time.monotonic() + 2
                        while time.monotonic() < deadline:
                            status = client.get(status_url).json()
                            if status["status"] == "failed":
                                break
                            time.sleep(0.01)
        self.assertEqual(status["error"], "Transcription failed.")
        log_text = "\n".join(captured.output)
        self.assertIn("event=background_job_failed", log_text)
        self.assertNotIn("C:/private/media", log_text)


class StartupConfigurationTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_whisper_configuration_stops_startup_before_worker_or_media_checks(self):
        with patch("app.main.validate_transcription_config", side_effect=RuntimeError("invalid config")):
            with patch("app.main.check_media_tools") as media_check:
                with patch("app.main.InProcessJobManager") as job_manager:
                    with self.assertLogs("app.main", level="ERROR") as captured:
                        with self.assertRaisesRegex(RuntimeError, "invalid config"):
                            async with main.app.router.lifespan_context(main.app):
                                self.fail("Application should not start with invalid inference settings.")
        media_check.assert_not_called()
        job_manager.assert_not_called()
        self.assertIn("event=whisper_configuration_invalid", captured.output[0])
