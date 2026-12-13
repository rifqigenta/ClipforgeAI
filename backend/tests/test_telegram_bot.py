import unittest
from unittest.mock import Mock, patch

from app.telegram_bot import (
    BackendAPIError,
    BotConfig,
    BotConfigurationError,
    BackendClient,
    ClipForgeTelegramBot,
    TELEGRAM_DOWNLOAD_LIMIT,
    TelegramAPIError,
    TelegramClient,
    _safe_video_filename,
)


TOKEN = "123456:abcdefghijklmnopqrstuvwxyzABCDEFG"
CHAT_ID = 987654321


def config(**overrides):
    values = {
        "CLIPFORGE_TELEGRAM_BOT_TOKEN": TOKEN,
        "CLIPFORGE_TELEGRAM_ALLOWED_CHAT_IDS": str(CHAT_ID),
    }
    values.update(overrides)
    return BotConfig.from_env(values)


class BotConfigTests(unittest.TestCase):
    def test_reads_token_allowlist_and_local_api_address(self):
        value = config(CLIPFORGE_API_BASE_URL="http://localhost:8000")
        self.assertEqual(value.token, TOKEN)
        self.assertEqual(value.authorized_chat_ids, frozenset({CHAT_ID}))
        self.assertEqual(value.api_base_url, "http://localhost:8000")

    def test_requires_valid_token_and_nonempty_authorized_allowlist(self):
        for values in (
            {"CLIPFORGE_TELEGRAM_ALLOWED_CHAT_IDS": str(CHAT_ID)},
            {"CLIPFORGE_TELEGRAM_BOT_TOKEN": "not-a-token", "CLIPFORGE_TELEGRAM_ALLOWED_CHAT_IDS": str(CHAT_ID)},
            {"CLIPFORGE_TELEGRAM_BOT_TOKEN": TOKEN},
            {"CLIPFORGE_TELEGRAM_BOT_TOKEN": TOKEN, "CLIPFORGE_TELEGRAM_ALLOWED_CHAT_IDS": "1,nope"},
        ):
            with self.subTest(values=values), self.assertRaises(BotConfigurationError):
                BotConfig.from_env(values)

    def test_upload_uses_bounded_raw_media_endpoint_and_encoded_filename(self):
        class Response:
            status = 201

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return b'{"input_path":"sample one.mp4","size_bytes":5}'

        with patch("app.telegram_bot.urlopen", return_value=Response()) as open_url:
            result = BackendClient("http://127.0.0.1:8000").upload("sample one.mp4", b"bytes")
        request = open_url.call_args.args[0]
        self.assertEqual(result["input_path"], "sample one.mp4")
        self.assertEqual(request.data, b"bytes")
        self.assertEqual(request.get_header("Content-type"), "application/octet-stream")
        self.assertEqual(request.get_header("X-filename"), "sample%20one.mp4")

    def test_telegram_download_rejects_path_traversal_before_network_access(self):
        client = TelegramClient(TOKEN)
        with patch("app.telegram_bot.urlopen") as open_url:
            with self.assertRaises(TelegramAPIError):
                client.download("../outside.mp4", 10)
        open_url.assert_not_called()

    def test_backend_client_uses_existing_transcript_highlight_render_and_status_routes(self):
        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return b"{}"

        with patch("app.telegram_bot.urlopen", side_effect=[Response() for _ in range(5)]) as open_url:
            client = BackendClient("http://127.0.0.1:8000")
            client.transcribe("episode.mp4")
            client.highlights({"duration": 30, "segments": []})
            client.submit_render("episode.mp4", {"duration": 30, "segments": []}, {"start": 0, "end": 20})
            client.job("a" * 32)
            client.clips()
        requests = [call.args[0] for call in open_url.call_args_list]
        self.assertEqual([request.full_url.removeprefix("http://127.0.0.1:8000") for request in requests], [
            "/video/transcribe", "/video/highlights", "/jobs/renders", f"/jobs/{'a' * 32}", "/clips?limit=5&offset=0",
        ])

    def test_invalid_remote_token_is_reported_without_exposing_token(self):
        telegram = Mock()
        bot = ClipForgeTelegramBot(config(), telegram, Mock())
        telegram.call.side_effect = TelegramAPIError("getMe", 401)
        with self.assertRaises(BotConfigurationError) as caught:
            bot.run()
        self.assertNotIn(TOKEN, str(caught.exception))

    def test_rejects_non_loopback_backend_addresses_and_credentials(self):
        for url in ("http://example.com", "http://127.0.0.1:8000/path", "http://user@127.0.0.1"):
            with self.subTest(url=url), self.assertRaises(BotConfigurationError):
                config(CLIPFORGE_API_BASE_URL=url)


class TelegramBotTests(unittest.TestCase):
    def setUp(self):
        self.telegram = Mock()
        self.backend = Mock()
        self.bot = ClipForgeTelegramBot(config(), self.telegram, self.backend)

    def test_ignores_unauthorized_chat_before_any_bot_or_backend_action(self):
        self.bot.handle_update({"message": {"chat": {"id": 77}, "text": "/status"}})
        self.telegram.call.assert_not_called()
        self.backend.health.assert_not_called()

    def test_help_command_lists_supported_workflow(self):
        self.bot.handle_update({"message": {"chat": {"id": CHAT_ID}, "text": "/help"}})
        payload = self.telegram.call.call_args.args[1]
        self.assertIn("Send a video", payload["text"])
        self.assertIn("/job", payload["text"])

    def test_status_command_uses_existing_health_route(self):
        self.backend.health.return_value = {"status": "healthy"}
        self.bot.handle_update({"message": {"chat": {"id": CHAT_ID}, "text": "/status"}})
        self.backend.health.assert_called_once_with()
        self.assertIn("healthy", self.telegram.call.call_args.args[1]["text"])

    def test_rejects_unsupported_path_like_and_oversized_uploads_before_download(self):
        self.assertFalse(_safe_video_filename("../outside.mp4"))
        self.assertFalse(_safe_video_filename("notes.txt"))
        self.bot.handle_update({"message": {"chat": {"id": CHAT_ID}, "document": {
            "file_id": "file", "file_name": "video.mp4", "file_size": TELEGRAM_DOWNLOAD_LIMIT + 1,
        }}})
        self.assertEqual(self.telegram.call.call_count, 1)
        self.backend.upload.assert_not_called()
        self.assertIn("20 MB", self.telegram.call.call_args.args[1]["text"])

    def test_upload_transcription_highlights_and_candidate_render_use_existing_api_contracts(self):
        transcription = {"duration": 48.0, "segments": [{"start": 1, "end": 4, "text": "A highlight!"}]}
        candidate = {"start": 1.0, "end": 31.0, "score": 82.5, "reasons": ["pacing"]}
        self.telegram.call.side_effect = lambda method, _payload: (
            {"file_path": "videos/sample.mp4"} if method == "getFile" else None
        )
        self.telegram.download.return_value = b"video bytes"
        self.backend.upload.return_value = {"input_path": "sample.mp4", "size_bytes": 11}
        self.backend.transcribe.return_value = transcription
        self.backend.highlights.return_value = {"candidates": [candidate]}

        self.bot.handle_update({"message": {"chat": {"id": CHAT_ID}, "video": {
            "file_id": "telegram-file-id", "file_name": "sample.mp4", "file_size": 11,
        }}})

        self.backend.upload.assert_called_once_with("sample.mp4", b"video bytes")
        self.backend.transcribe.assert_called_once_with("sample.mp4")
        self.backend.highlights.assert_called_once_with(transcription)
        suggestion = self.telegram.call.call_args_list[-1].args[1]
        self.assertIn("heuristic", suggestion["text"])
        self.assertEqual(suggestion["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "render:0")

        self.telegram.call.side_effect = lambda _method, _payload: None
        self.backend.submit_render.return_value = {"job_id": "a" * 32, "status": "queued"}
        self.bot.handle_update({"callback_query": {
            "id": "callback-1", "data": "render:0", "message": {"chat": {"id": CHAT_ID}},
        }})
        self.backend.submit_render.assert_called_once_with("sample.mp4", transcription, candidate)
        self.assertIn("/job " + "a" * 32, self.telegram.call.call_args_list[-1].args[1]["text"])

    def test_job_status_is_read_from_backend_without_fabricated_progress(self):
        self.backend.job.return_value = {"job_id": "b" * 32, "status": "processing"}
        self.bot.handle_update({"message": {"chat": {"id": CHAT_ID}, "text": "/job " + "b" * 32}})
        self.backend.job.assert_called_once_with("b" * 32)
        message = self.telegram.call.call_args.args[1]["text"]
        self.assertIn("processing", message)
        self.assertIn("does not provide percentage", message)

    def test_backend_and_telegram_failures_are_sanitized_for_users(self):
        self.backend.health.side_effect = BackendAPIError()
        self.bot.handle_update({"message": {"chat": {"id": CHAT_ID}, "text": "/status"}})
        self.assertIn("Cannot reach", self.telegram.call.call_args.args[1]["text"])

        with patch("app.telegram_bot.urlopen", side_effect=OSError("failed https://api.telegram.org/bot" + TOKEN)):
            with self.assertRaises(TelegramAPIError) as caught:
                TelegramClient(TOKEN).call("getMe")
        self.assertNotIn(TOKEN, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
