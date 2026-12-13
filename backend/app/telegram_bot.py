"""Optional long-polling Telegram client for the local ClipForge API.

Run separately from FastAPI with ``python -m app.telegram_bot``. API transport
uses the standard library; the already-declared python-dotenv package loads the
optional local ``.env`` file. No additional runtime package is required.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import ipaddress
import json
import logging
import math
import os
from pathlib import PurePath, PureWindowsPath
import re
import time
from http.client import HTTPException as HTTPProtocolError
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

from dotenv import load_dotenv


logger = logging.getLogger("clipforge.telegram")
TELEGRAM_DOWNLOAD_LIMIT = 20_000_000
MAX_BACKEND_JSON_BYTES = 8 * 1024 * 1024
SUPPORTED_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
TOKEN_PATTERN = re.compile(r"^[0-9]{5,}:[A-Za-z0-9_-]{20,}$")
JOB_ID_PATTERN = re.compile(r"^[a-f0-9]{32}$")
MAX_CACHED_TRANSCRIPTS = 3


class BotConfigurationError(ValueError):
    """Telegram process configuration is missing or unsafe."""


class TelegramAPIError(RuntimeError):
    def __init__(self, method: str, status: int | None = None):
        self.method = method
        self.status = status
        super().__init__(f"Telegram request {method} failed.")


class BackendAPIError(RuntimeError):
    def __init__(self, status: int | None = None):
        self.status = status
        super().__init__("The local ClipForge API request failed.")


@dataclass(frozen=True)
class BotConfig:
    token: str
    authorized_chat_ids: frozenset[int]
    api_base_url: str = "http://127.0.0.1:8000"

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "BotConfig":
        values = os.environ if environ is None else environ
        token = values.get("CLIPFORGE_TELEGRAM_BOT_TOKEN", "").strip()
        if not TOKEN_PATTERN.fullmatch(token):
            raise BotConfigurationError(
                "CLIPFORGE_TELEGRAM_BOT_TOKEN is missing or has an invalid format."
            )

        raw_ids = values.get("CLIPFORGE_TELEGRAM_ALLOWED_CHAT_IDS", "").strip()
        if not raw_ids:
            raise BotConfigurationError("At least one authorized Telegram chat ID is required.")
        chat_ids: set[int] = set()
        try:
            for raw_id in raw_ids.split(","):
                if not re.fullmatch(r"-?[0-9]{1,20}", raw_id.strip()):
                    raise ValueError
                chat_ids.add(int(raw_id.strip()))
        except ValueError as error:
            raise BotConfigurationError("Authorized chat IDs must be comma-separated integers.") from error
        if not chat_ids:
            raise BotConfigurationError("At least one authorized Telegram chat ID is required.")

        api_base_url = values.get("CLIPFORGE_API_BASE_URL", "http://127.0.0.1:8000").strip()
        _validate_local_api_url(api_base_url)
        return cls(token, frozenset(chat_ids), api_base_url.rstrip("/"))


def _validate_local_api_url(value: str) -> None:
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        local_host = host == "localhost" or (host is not None and ipaddress.ip_address(host).is_loopback)
        parsed.port  # Access validates that any explicitly supplied port is numeric and in range.
        valid = (
            parsed.scheme in {"http", "https"}
            and local_host
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and parsed.path in {"", "/"}
        )
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise BotConfigurationError("CLIPFORGE_API_BASE_URL must be a loopback URL without credentials or a path.")


class TelegramClient:
    """Small, bounded Bot API client; exceptions never include request URLs."""

    def __init__(self, token: str, timeout: float = 40.0):
        self._token = token
        self._timeout = timeout

    def call(self, method: str, payload: dict[str, Any] | None = None) -> Any:
        body = json.dumps(payload or {}).encode("utf-8")
        request = Request(
            f"https://api.telegram.org/bot{self._token}/{method}",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=self._timeout) as response:
                data = response.read(MAX_BACKEND_JSON_BYTES + 1)
            if len(data) > MAX_BACKEND_JSON_BYTES:
                raise TelegramAPIError(method)
            result = json.loads(data)
        except HTTPError as error:
            raise TelegramAPIError(method, error.code) from None
        except (URLError, TimeoutError, OSError, HTTPProtocolError, ValueError, json.JSONDecodeError):
            raise TelegramAPIError(method) from None
        if not isinstance(result, dict) or result.get("ok") is not True:
            status = result.get("error_code") if isinstance(result, dict) else None
            raise TelegramAPIError(method, status if isinstance(status, int) else None)
        return result.get("result")

    def download(self, file_path: str, expected_size: int) -> bytes:
        if not isinstance(file_path, str) or not file_path or len(file_path) > 512:
            raise TelegramAPIError("getFile")
        if file_path.startswith(("/", "\\")) or "\\" in file_path:
            raise TelegramAPIError("getFile")
        parts = file_path.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise TelegramAPIError("getFile")
        if expected_size < 1 or expected_size > TELEGRAM_DOWNLOAD_LIMIT:
            raise ValueError("Telegram file size is outside the supported limit.")
        url = f"https://api.telegram.org/file/bot{self._token}/{quote(file_path, safe='/')}"
        try:
            with urlopen(url, timeout=self._timeout) as response:
                data = response.read(TELEGRAM_DOWNLOAD_LIMIT + 1)
        except (HTTPError, URLError, TimeoutError, OSError, HTTPProtocolError):
            raise TelegramAPIError("getFile") from None
        if len(data) > TELEGRAM_DOWNLOAD_LIMIT or len(data) != expected_size:
            raise ValueError("Telegram file size did not match its metadata.")
        return data


class BackendClient:
    """Calls only fixed local API routes and keeps response sizes bounded."""

    def __init__(self, base_url: str, timeout: float = 600.0):
        _validate_local_api_url(base_url)
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout

    def _request(self, method: str, path: str, payload: Any = None, *, headers: dict[str, str] | None = None) -> Any:
        if not path.startswith("/") or ".." in path.split("/"):
            raise BackendAPIError()
        if isinstance(payload, bytes):
            data = payload
        else:
            data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request_headers = {"Accept": "application/json", **(headers or {})}
        if data is not None and not isinstance(payload, bytes) and "Content-Type" not in request_headers:
            request_headers["Content-Type"] = "application/json"
        request = Request(self._base_url + path, data=data, headers=request_headers, method=method)
        try:
            with urlopen(request, timeout=self._timeout) as response:
                result = response.read(MAX_BACKEND_JSON_BYTES + 1)
                if len(result) > MAX_BACKEND_JSON_BYTES:
                    raise BackendAPIError(response.status)
            return None if not result else json.loads(result)
        except HTTPError as error:
            raise BackendAPIError(error.code) from None
        except (URLError, TimeoutError, OSError, HTTPProtocolError, ValueError, json.JSONDecodeError):
            raise BackendAPIError() from None

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/health")

    def upload(self, filename: str, data: bytes) -> dict[str, Any]:
        if not _safe_video_filename(filename) or not data or len(data) > TELEGRAM_DOWNLOAD_LIMIT:
            raise ValueError("Unsupported or oversized media file.")
        return self._request(
            "POST", "/media", data,
            headers={"Content-Type": "application/octet-stream", "X-Filename": quote(filename, safe="")},
        )

    def transcribe(self, input_path: str) -> dict[str, Any]:
        return self._request("POST", "/video/transcribe", {"input_path": input_path})

    def highlights(self, transcription: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/video/highlights", {
            "duration": transcription.get("duration"),
            "segments": transcription.get("segments"),
        })

    def submit_render(self, input_path: str, transcription: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/jobs/renders", {
            "input_path": input_path,
            "clip_start": candidate.get("start"),
            "clip_end": candidate.get("end"),
            "transcription": transcription,
            "template_id": "highlight",
        })

    def job(self, job_id: str) -> dict[str, Any]:
        if not JOB_ID_PATTERN.fullmatch(job_id):
            raise ValueError("Invalid job ID.")
        return self._request("GET", f"/jobs/{job_id}")

    def clips(self) -> dict[str, Any]:
        return self._request("GET", "/clips?limit=5&offset=0")


def _safe_video_filename(filename: str) -> bool:
    if not filename or len(filename) > 160 or filename.strip() != filename:
        return False
    if PurePath(filename).name != filename or PureWindowsPath(filename).name != filename:
        return False
    if any(ord(character) < 32 or character in '<>:"/\\|?*' for character in filename):
        return False
    if PurePath(filename).suffix.lower() not in SUPPORTED_EXTENSIONS:
        return False
    return PurePath(filename).stem.upper().split(".")[0] not in {
        "CON", "PRN", "AUX", "NUL", *(f"COM{index}" for index in range(1, 10)),
        *(f"LPT{index}" for index in range(1, 10)),
    }


def _timestamp(seconds: Any) -> str:
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or not math.isfinite(seconds) or seconds < 0:
        return "--:--"
    total = int(seconds)
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"


class ClipForgeTelegramBot:
    def __init__(self, config: BotConfig, telegram: TelegramClient | None = None, backend: BackendClient | None = None):
        self.config = config
        self.telegram = telegram or TelegramClient(config.token)
        self.backend = backend or BackendClient(config.api_base_url)
        self._offset = 0
        self._transcripts: OrderedDict[int, tuple[str, dict[str, Any], list[dict[str, Any]]]] = OrderedDict()

    def run(self) -> None:
        while True:
            try:
                self.telegram.call("getMe")
                break
            except TelegramAPIError as error:
                if error.status in {401, 404}:
                    raise BotConfigurationError("Telegram rejected the bot token.") from None
                logger.warning("Telegram is unavailable during startup; retrying.")
                time.sleep(2)
        logger.info("Telegram bot connected.")
        while True:
            try:
                updates = self.telegram.call("getUpdates", {
                    "offset": self._offset,
                    "timeout": 30,
                    "allowed_updates": ["message", "callback_query"],
                })
                for update in updates or []:
                    if isinstance(update, dict) and isinstance(update.get("update_id"), int):
                        self._offset = update["update_id"] + 1
                        self.handle_update(update)
            except TelegramAPIError as error:
                if error.status in {401, 404}:
                    raise BotConfigurationError("Telegram rejected the bot token or polling request.") from None
                logger.warning("Telegram connection failed; retrying.")
                time.sleep(2)

    def handle_update(self, update: dict[str, Any]) -> None:
        message = update.get("message")
        callback = update.get("callback_query")
        chat = (message or {}).get("chat") if isinstance(message, dict) else None
        if chat is None and isinstance(callback, dict):
            chat = (callback.get("message") or {}).get("chat")
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        if not isinstance(chat_id, int):
            return
        if chat_id not in self.config.authorized_chat_ids:
            logger.warning("Ignored update from an unauthorized Telegram chat.")
            return
        if isinstance(callback, dict):
            self._handle_callback(chat_id, callback)
        elif isinstance(message, dict):
            self._handle_message(chat_id, message)

    def _send(self, chat_id: int, text: str, keyboard: list[list[dict[str, str]]] | None = None) -> None:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text[:4000]}
        if keyboard:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        try:
            self.telegram.call("sendMessage", payload)
        except TelegramAPIError:
            logger.warning("Telegram could not deliver a bot response.")

    def _handle_message(self, chat_id: int, message: dict[str, Any]) -> None:
        text = message.get("text")
        if isinstance(text, str) and text.startswith("/"):
            command, _, argument = text.partition(" ")
            command = command.split("@", 1)[0].lower()
            if command in {"/start", "/help"}:
                self._send(chat_id, "ClipForge local video workflow\n\nSend a video (up to 20 MB) to upload it to your local ClipForge API, transcribe it, and review heuristic highlight candidates. Choose a candidate to queue a vertical subtitled render.\n\nCommands: /status, /clips, /job <job_id>, /help")
            elif command == "/status":
                try:
                    status = self.backend.health()
                    self._send(chat_id, "Local ClipForge API is healthy." if status.get("status") == "healthy" else "Local ClipForge API returned an unexpected status.")
                except BackendAPIError:
                    self._send(chat_id, "Cannot reach the local ClipForge API. Start the backend and check CLIPFORGE_API_BASE_URL.")
            elif command == "/clips":
                self._list_clips(chat_id)
            elif command == "/job":
                self._show_job(chat_id, argument.strip())
            else:
                self._send(chat_id, "Unknown command. Use /help for supported commands.")
            return
        self._handle_media(chat_id, message)

    def _handle_media(self, chat_id: int, message: dict[str, Any]) -> None:
        media = message.get("video") or message.get("document")
        if not isinstance(media, dict):
            self._send(chat_id, "Send a supported video file or use /help.")
            return
        filename = media.get("file_name")
        if not filename and isinstance(message.get("video"), dict) and media.get("mime_type") == "video/mp4":
            filename = "telegram-video.mp4"
        if not isinstance(filename, str) or not _safe_video_filename(filename):
            self._send(chat_id, "Unsupported video filename or format. Supported: MP4, MOV, MKV, WebM, AVI, M4V.")
            return
        file_size = media.get("file_size")
        file_id = media.get("file_id")
        if not isinstance(file_size, int) or isinstance(file_size, bool) or file_size < 1:
            self._send(chat_id, "Telegram did not provide valid file size information.")
            return
        if file_size > TELEGRAM_DOWNLOAD_LIMIT:
            self._send(chat_id, "This video exceeds Telegram's 20 MB bot download limit.")
            return
        if not isinstance(file_id, str) or not file_id:
            self._send(chat_id, "Telegram did not provide a valid video reference.")
            return
        self._send(chat_id, "Uploading the selected video to your local ClipForge API…")
        try:
            file_info = self.telegram.call("getFile", {"file_id": file_id})
            if not isinstance(file_info, dict):
                raise TelegramAPIError("getFile")
            data = self.telegram.download(file_info.get("file_path"), file_size)
            uploaded = self.backend.upload(filename, data)
            input_path = uploaded.get("input_path") if isinstance(uploaded, dict) else None
            if input_path != filename or not _safe_video_filename(input_path):
                raise BackendAPIError()
            self._send(chat_id, "Video accepted. Transcribing locally; this may take a while.")
            transcription = self.backend.transcribe(input_path)
            if not isinstance(transcription, dict):
                raise BackendAPIError()
            highlights = self.backend.highlights(transcription)
            candidates = highlights.get("candidates", []) if isinstance(highlights, dict) else []
            if not isinstance(candidates, list):
                candidates = []
            candidates = [candidate for candidate in candidates[:5] if isinstance(candidate, dict)]
            if not candidates:
                self._send(chat_id, "Transcription completed, but no highlight candidates were found.")
                return
            self._transcripts[chat_id] = (input_path, transcription, candidates)
            self._transcripts.move_to_end(chat_id)
            while len(self._transcripts) > MAX_CACHED_TRANSCRIPTS:
                self._transcripts.popitem(last=False)
            lines = ["Highlight suggestions (heuristic scores; review before rendering):"]
            keyboard = []
            for index, candidate in enumerate(candidates):
                score = candidate.get("score")
                score_text = f"{score:g}/100" if isinstance(score, (int, float)) and not isinstance(score, bool) and math.isfinite(score) else "score unavailable"
                lines.append(f"{index + 1}. {_timestamp(candidate.get('start'))}–{_timestamp(candidate.get('end'))} · {score_text}")
                reasons = candidate.get("reasons")
                if isinstance(reasons, list) and reasons:
                    lines.append("   " + "; ".join(str(reason)[:100] for reason in reasons[:2]))
                keyboard.append([{"text": f"Render candidate {index + 1}", "callback_data": f"render:{index}"}])
            self._send(chat_id, "\n".join(lines), keyboard)
        except (TelegramAPIError, BackendAPIError, ValueError, AttributeError, TypeError) as error:
            logger.warning("Telegram media workflow failed for an authorized chat.")
            if isinstance(error, BackendAPIError):
                if error.status == 413:
                    message = "The video exceeds the configured local upload limit."
                elif error.status in {415, 422}:
                    message = "The file is unsupported or is not a readable video."
                elif error.status == 409:
                    message = "A video with that filename already exists in the local media workspace."
                elif error.status == 429:
                    message = "The local media processor is busy. Try again shortly."
                else:
                    message = "Could not process that video. Check the local API and FFmpeg/FFprobe, then try again."
            else:
                message = "Could not process that video. Check the local API and FFmpeg/FFprobe, then try again."
            self._send(chat_id, message)

    def _handle_callback(self, chat_id: int, callback: dict[str, Any]) -> None:
        callback_id = callback.get("id")
        data = callback.get("data", "")
        try:
            self.telegram.call("answerCallbackQuery", {"callback_query_id": callback_id})
        except TelegramAPIError:
            logger.warning("Telegram could not acknowledge a callback.")
        match = re.fullmatch(r"render:([0-4])", data if isinstance(data, str) else "")
        session = self._transcripts.get(chat_id)
        if not match or session is None:
            self._send(chat_id, "This selection has expired. Send the video again to create fresh suggestions.")
            return
        index = int(match.group(1))
        input_path, transcription, candidates = session
        if index >= len(candidates):
            self._send(chat_id, "This selection is no longer available. Send the video again.")
            return
        try:
            job = self.backend.submit_render(input_path, transcription, candidates[index])
            job_id = job.get("job_id") if isinstance(job, dict) else None
            if not isinstance(job_id, str) or not JOB_ID_PATTERN.fullmatch(job_id):
                raise BackendAPIError()
            status = job.get("status", "queued")
            self._send(chat_id, f"Render queued ({status}). Check its status with /job {job_id}. No percentage progress is available.")
        except BackendAPIError as error:
            message = "The render queue is full or the backend is busy; try again shortly." if error.status == 429 else "Could not queue the render. Check the local ClipForge API and try again."
            self._send(chat_id, message)

    def _show_job(self, chat_id: int, job_id: str) -> None:
        if not JOB_ID_PATTERN.fullmatch(job_id):
            self._send(chat_id, "Usage: /job <32-character job ID>")
            return
        try:
            job = self.backend.job(job_id)
        except BackendAPIError as error:
            self._send(chat_id, "Job not found." if error.status == 404 else "Cannot read job status from the local API.")
            return
        if not isinstance(job, dict):
            self._send(chat_id, "Job status response is unavailable.")
            return
        status = job.get("status", "unavailable")
        if status == "completed":
            self._send(chat_id, f"Job {job_id} completed. Open the local dashboard to preview or download the clip.")
        elif status == "failed":
            self._send(chat_id, f"Job {job_id} failed. Open the local dashboard for details.")
        elif status in {"queued", "processing"}:
            self._send(chat_id, f"Job {job_id} is {status}. The API does not provide percentage progress.")
        else:
            self._send(chat_id, f"Job {job_id} status is unavailable.")

    def _list_clips(self, chat_id: int) -> None:
        try:
            response = self.backend.clips()
        except BackendAPIError:
            self._send(chat_id, "Cannot list clips from the local API.")
            return
        clips = response.get("clips", []) if isinstance(response, dict) else []
        if not clips:
            self._send(chat_id, "No generated clips are available yet.")
            return
        lines = ["Recent generated clips:"]
        for clip in clips[:5]:
            name = clip.get("filename") if isinstance(clip, dict) else None
            size = clip.get("size_bytes") if isinstance(clip, dict) else None
            if isinstance(name, str) and _safe_video_filename(name):
                size_label = f"{size / (1024 * 1024):.1f} MiB" if isinstance(size, int) and size >= 0 else "size unavailable"
                lines.append(f"• {name} ({size_label})")
        self._send(chat_id, "\n".join(lines) if len(lines) > 1 else "No generated clips are available yet.")


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=os.getenv("CLIPFORGE_TELEGRAM_LOG_LEVEL", "INFO").upper(), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    config = BotConfig.from_env()
    bot = ClipForgeTelegramBot(config)
    try:
        bot.run()
    except KeyboardInterrupt:
        logger.info("Telegram bot stopped.")


if __name__ == "__main__":
    main()
