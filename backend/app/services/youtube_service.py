"""Official YouTube API integration. Source video files are never fetched from YouTube."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import time
from threading import Lock
from typing import BinaryIO
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


VIDEO_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{11}$")
MAX_METADATA_RESPONSE_BYTES = 1024 * 1024
MAX_OAUTH_RESPONSE_BYTES = 64 * 1024
MAX_UPLOAD_RESPONSE_BYTES = 64 * 1024
UPLOAD_CHUNK_BYTES = 8 * 1024 * 1024
MAX_OUTPUT_BYTES = 512 * 1024 * 1024
MAX_OUTPUT_DURATION_SECONDS = 90
OAUTH_SCOPE = "https://www.googleapis.com/auth/youtube.upload"
YOUTUBE_API_ROOT = "https://youtube.googleapis.com/youtube/v3"
OAUTH_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
OAUTH_REVOKE_URL = "https://oauth2.googleapis.com/revoke"


class YouTubeValidationError(ValueError):
    pass


class YouTubeNotConfigured(RuntimeError):
    def __init__(self, public_message: str):
        super().__init__(public_message)
        self.public_message = public_message


class YouTubeAuthorizationError(RuntimeError):
    def __init__(self, public_message: str):
        super().__init__(public_message)
        self.public_message = public_message


class YouTubeRemoteError(RuntimeError):
    def __init__(self, public_message: str, *, status: str = "failed"):
        super().__init__(public_message)
        self.public_message = public_message
        self.status = status


class YouTubeSourceUnavailable(RuntimeError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


def _open_fixed_api(request: Request, timeout: float):
    """Use the configured fixed API URL and reject redirects to any destination."""
    return build_opener(_NoRedirect()).open(request, timeout=timeout)


def _read_limited(response, limit: int) -> bytes:
    data = response.read(limit + 1)
    if len(data) > limit:
        raise YouTubeRemoteError("YouTube returned an oversized response.")
    return data


def normalize_youtube_url(value: str) -> tuple[str, str]:
    if not isinstance(value, str) or len(value) > 2048 or value.strip() != value:
        raise YouTubeValidationError("Enter a supported YouTube video URL.")
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme.lower() != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or parsed.fragment
        ):
            raise YouTubeValidationError("Use a secure YouTube video URL without credentials or fragments.")
    except ValueError as error:
        raise YouTubeValidationError("Enter a valid YouTube video URL.") from error

    host = (parsed.hostname or "").lower().rstrip(".")
    path = parsed.path.strip("/").split("/")
    video_id = ""
    if host in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
        if len(path) == 1 and path[0] == "watch":
            values = parse_qs(parsed.query, keep_blank_values=True).get("v", [])
            if len(values) == 1:
                video_id = values[0]
        elif len(path) == 2 and path[0] in {"shorts", "embed", "live"}:
            video_id = path[1]
    elif host in {"youtu.be", "www.youtu.be"} and len(path) == 1:
        video_id = path[0]

    if not VIDEO_ID_PATTERN.fullmatch(video_id):
        raise YouTubeValidationError("That URL is not a supported YouTube video link.")
    return f"https://www.youtube.com/watch?v={video_id}", video_id


def _response_json(response, limit: int) -> dict:
    try:
        payload = json.loads(_read_limited(response, limit))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise YouTubeRemoteError("YouTube returned an unreadable response.") from error
    if not isinstance(payload, dict):
        raise YouTubeRemoteError("YouTube returned an unreadable response.")
    return payload


def _safe_error_status(error: HTTPError) -> str:
    if error.code == 401:
        return "authorization_required"
    if error.code == 403:
        return "quota_or_permission_error"
    if error.code == 429:
        return "rate_limited"
    if error.code >= 500:
        return "temporarily_unavailable"
    return "failed"


@dataclass(frozen=True)
class YouTubeVideoMetadata:
    video_id: str
    title: str
    channel_title: str
    duration: str | None
    published_at: str | None
    thumbnail_url: str | None


class WindowsDPAPI:
    """Protect local OAuth token data for the current Windows user."""

    @staticmethod
    def _crypt(data: bytes, protect: bool) -> bytes:
        if os.name != "nt":
            raise YouTubeNotConfigured("Secure YouTube token storage is available on Windows only.")

        class DataBlob(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

        source_buffer = ctypes.create_string_buffer(data)
        source = DataBlob(len(data), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_byte)))
        destination = DataBlob()
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        data_blob = ctypes.POINTER(DataBlob)
        if protect:
            crypt32.CryptProtectData.argtypes = [data_blob, wintypes.LPCWSTR, data_blob, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, data_blob]
        else:
            crypt32.CryptUnprotectData.argtypes = [data_blob, ctypes.POINTER(wintypes.LPWSTR), data_blob, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, data_blob]
        crypt32.CryptProtectData.restype = wintypes.BOOL
        crypt32.CryptUnprotectData.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        if protect:
            ok = crypt32.CryptProtectData(ctypes.byref(source), None, None, None, None, 0x1, ctypes.byref(destination))
        else:
            ok = crypt32.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 0x1, ctypes.byref(destination))
        if not ok:
            raise YouTubeNotConfigured("Secure YouTube token storage is unavailable.")
        try:
            return ctypes.string_at(destination.pbData, destination.cbData)
        finally:
            kernel32.LocalFree(ctypes.cast(destination.pbData, ctypes.c_void_p))

    @classmethod
    def protect(cls, data: bytes) -> bytes:
        return cls._crypt(data, True)

    @classmethod
    def unprotect(cls, data: bytes) -> bytes:
        return cls._crypt(data, False)


class YouTubeTokenStore:
    def __init__(self, path: Path, protector=WindowsDPAPI):
        self.path = Path(path)
        self.protector = protector
        self._lock = Lock()

    def load(self) -> dict | None:
        with self._lock:
            try:
                sealed = self.path.read_bytes()
            except FileNotFoundError:
                return None
            if not sealed.startswith(b"CFYT1"):
                raise YouTubeAuthorizationError("Stored YouTube authorization is invalid; disconnect and reconnect.")
            try:
                value = json.loads(self.protector.unprotect(sealed[5:]))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                raise YouTubeAuthorizationError("Stored YouTube authorization is unavailable; reconnect your account.") from error
            if not isinstance(value, dict) or not isinstance(value.get("refresh_token"), str):
                raise YouTubeAuthorizationError("Stored YouTube authorization is invalid; reconnect your account.")
            return value

    def save(self, value: dict) -> None:
        encoded = json.dumps(value, separators=(",", ":")).encode("utf-8")
        sealed = b"CFYT1" + self.protector.protect(encoded)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        with self._lock:
            try:
                with tempfile.NamedTemporaryFile(prefix=".youtube-token-", dir=self.path.parent, delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(sealed)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

    def delete(self) -> None:
        with self._lock:
            self.path.unlink(missing_ok=True)


class YouTubeIntegrationService:
    def __init__(self, token_store: YouTubeTokenStore | None = None):
        storage = Path(__file__).resolve().parents[2] / "storage" / "youtube" / "tokens.dpapi"
        self.token_store = token_store or YouTubeTokenStore(storage)
        self._states: dict[str, tuple[float, str]] = {}
        self._state_lock = Lock()

    @staticmethod
    def configured() -> bool:
        return all(os.getenv(key, "").strip() for key in (
            "YOUTUBE_OAUTH_CLIENT_ID", "YOUTUBE_OAUTH_CLIENT_SECRET", "YOUTUBE_OAUTH_REDIRECT_URI",
        ))

    @staticmethod
    def _redirect_uri() -> str:
        value = os.getenv("YOUTUBE_OAUTH_REDIRECT_URI", "").strip()
        parsed = urlsplit(value)
        if (
            parsed.scheme != "http"
            or parsed.hostname not in {"127.0.0.1", "localhost"}
            or parsed.path != "/youtube/oauth/callback"
            or parsed.username or parsed.password or parsed.query or parsed.fragment
        ):
            raise YouTubeNotConfigured("Configure a loopback YouTube OAuth callback URL.")
        return value

    def account_status(self) -> dict:
        try:
            connected = self.token_store.load() is not None
        except YouTubeAuthorizationError:
            connected = False
        return {"configured": self.configured(), "connected": connected}

    def create_authorization_url(self) -> str:
        if not self.configured():
            raise YouTubeNotConfigured("YouTube OAuth is not configured on this backend.")
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        now = time.time()
        with self._state_lock:
            self._states = {key: value for key, value in self._states.items() if value[0] > now}
            if len(self._states) >= 16:
                raise YouTubeRemoteError("Too many pending YouTube authorization attempts. Try again shortly.", status="busy")
            self._states[state] = (now + 600, verifier)
        params = {
            "client_id": os.environ["YOUTUBE_OAUTH_CLIENT_ID"],
            "redirect_uri": self._redirect_uri(),
            "response_type": "code",
            "scope": OAUTH_SCOPE,
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return f"{OAUTH_AUTHORIZE_URL}?{urlencode(params)}"

    def consume_oauth_state(self, state: str | None) -> str | None:
        if not state or len(state) > 256:
            return False
        with self._state_lock:
            expiry = self._states.pop(state, None)
        return expiry[1] if expiry is not None and expiry[0] >= time.time() else None

    def _token_request(self, data: dict[str, str]) -> dict:
        body = urlencode(data).encode("ascii")
        request = Request(OAUTH_TOKEN_URL, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
        try:
            with _open_fixed_api(request, 15) as response:
                payload = _response_json(response, MAX_OAUTH_RESPONSE_BYTES)
        except HTTPError as error:
            status = _safe_error_status(error)
            if error.code in {400, 401}:
                raise YouTubeAuthorizationError("Google authorization failed or was revoked. Reconnect the YouTube account.") from error
            raise YouTubeRemoteError("Google authorization is temporarily unavailable.", status=status) from error
        except (URLError, TimeoutError, OSError) as error:
            raise YouTubeRemoteError("Google authorization could not be reached.", status="temporarily_unavailable") from error
        if not isinstance(payload.get("access_token"), str) or not payload["access_token"] or len(payload["access_token"]) > 4096:
            raise YouTubeAuthorizationError("Google did not return a usable authorization token.")
        return payload

    @staticmethod
    def _token_expiry(payload: dict) -> float:
        expires = payload.get("expires_in", 0)
        if isinstance(expires, bool):
            raise YouTubeRemoteError("Google returned invalid authorization timing data.")
        try:
            seconds = int(expires)
        except (TypeError, ValueError, OverflowError) as error:
            raise YouTubeRemoteError("Google returned invalid authorization timing data.") from error
        if not 0 <= seconds <= 86400:
            raise YouTubeRemoteError("Google returned invalid authorization timing data.")
        return time.time() + seconds

    def exchange_code(self, code: str, code_verifier: str) -> None:
        if not self.configured() or not code or len(code) > 4096 or not code_verifier or len(code_verifier) > 256:
            raise YouTubeAuthorizationError("Google authorization response is invalid.")
        payload = self._token_request({
            "code": code,
            "client_id": os.environ["YOUTUBE_OAUTH_CLIENT_ID"],
            "client_secret": os.environ["YOUTUBE_OAUTH_CLIENT_SECRET"],
            "redirect_uri": self._redirect_uri(),
            "grant_type": "authorization_code",
            "code_verifier": code_verifier,
        })
        try:
            existing = self.token_store.load() or {}
        except YouTubeAuthorizationError:
            existing = {}
        refresh = payload.get("refresh_token") or existing.get("refresh_token")
        if not isinstance(refresh, str) or not refresh:
            raise YouTubeAuthorizationError("Google did not issue offline access. Reconnect and approve the requested permission.")
        if len(refresh) > 4096:
            raise YouTubeAuthorizationError("Google returned an invalid refresh token.")
        self.token_store.save({
            "refresh_token": refresh,
            "access_token": payload["access_token"],
            "expires_at": self._token_expiry(payload),
        })

    def _access_token(self) -> str:
        if not self.configured():
            raise YouTubeNotConfigured("YouTube OAuth is not configured on this backend.")
        tokens = self.token_store.load()
        if tokens is None:
            raise YouTubeAuthorizationError("Connect a YouTube account before uploading.")
        if float(tokens.get("expires_at", 0)) > time.time() + 60 and isinstance(tokens.get("access_token"), str):
            return tokens["access_token"]
        try:
            payload = self._token_request({
                "client_id": os.environ["YOUTUBE_OAUTH_CLIENT_ID"],
                "client_secret": os.environ["YOUTUBE_OAUTH_CLIENT_SECRET"],
                "refresh_token": tokens["refresh_token"],
                "grant_type": "refresh_token",
            })
        except YouTubeAuthorizationError:
            self.token_store.delete()
            raise
        tokens["access_token"] = payload["access_token"]
        tokens["expires_at"] = self._token_expiry(payload)
        self.token_store.save(tokens)
        return tokens["access_token"]

    def disconnect(self) -> None:
        try:
            tokens = self.token_store.load()
        except YouTubeAuthorizationError:
            tokens = None
        except YouTubeNotConfigured:
            self.token_store.delete()
            return
        if tokens is not None:
            body = urlencode({"token": tokens["refresh_token"]}).encode("ascii")
            request = Request(OAUTH_REVOKE_URL, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
            try:
                with _open_fixed_api(request, 10) as response:
                    response.read(1024)
            except Exception:
                # Local credentials are removed even when Google's revoke service is unreachable.
                pass
        self.token_store.delete()

    def lookup_video(self, video_id: str) -> YouTubeVideoMetadata | None:
        api_key = os.getenv("YOUTUBE_API_KEY", "").strip()
        if not api_key:
            raise YouTubeNotConfigured("Set YOUTUBE_API_KEY to retrieve YouTube video metadata.")
        query = urlencode({"part": "snippet,contentDetails", "id": video_id, "key": api_key})
        request = Request(f"{YOUTUBE_API_ROOT}/videos?{query}", headers={"Accept": "application/json"})
        try:
            with _open_fixed_api(request, 8) as response:
                payload = _response_json(response, MAX_METADATA_RESPONSE_BYTES)
        except HTTPError as error:
            raise YouTubeRemoteError("YouTube metadata could not be retrieved.", status=_safe_error_status(error)) from error
        except (URLError, TimeoutError, OSError) as error:
            raise YouTubeRemoteError("YouTube metadata could not be retrieved.", status="temporarily_unavailable") from error
        items = payload.get("items")
        if not isinstance(items, list) or not items or not isinstance(items[0], dict):
            return None
        item = items[0]
        snippet = item.get("snippet")
        details = item.get("contentDetails")
        if not isinstance(snippet, dict) or item.get("id") != video_id or not isinstance(snippet.get("title"), str):
            raise YouTubeRemoteError("YouTube returned incomplete video metadata.")
        thumbnails = snippet.get("thumbnails") if isinstance(snippet.get("thumbnails"), dict) else {}
        thumb = next((thumbnails.get(key, {}).get("url") for key in ("medium", "default", "high") if isinstance(thumbnails.get(key), dict) and isinstance(thumbnails[key].get("url"), str)), None)
        return YouTubeVideoMetadata(
            video_id=video_id,
            title=snippet["title"][:200],
            channel_title=str(snippet.get("channelTitle", ""))[:200],
            duration=details.get("duration") if isinstance(details, dict) and isinstance(details.get("duration"), str) else None,
            published_at=snippet.get("publishedAt") if isinstance(snippet.get("publishedAt"), str) else None,
            thumbnail_url=thumb,
        )

    def _api_request(self, request: Request, limit: int = MAX_UPLOAD_RESPONSE_BYTES):
        try:
            return _open_fixed_api(request, 30)
        except HTTPError as error:
            if error.code == 308:
                return error
            status = _safe_error_status(error)
            if error.code == 401:
                self.token_store.delete()
                raise YouTubeAuthorizationError("YouTube authorization expired or was revoked. Reconnect your account.") from error
            if error.code == 403:
                raise YouTubeRemoteError("YouTube rejected the upload because of quota or account permissions.", status=status) from error
            if error.code in {429} or error.code >= 500:
                raise YouTubeRemoteError("YouTube is temporarily unavailable. The upload may be retried.", status=status) from error
            raise YouTubeRemoteError("YouTube rejected the upload request.", status=status) from error
        except (URLError, TimeoutError, OSError) as error:
            raise YouTubeRemoteError("The connection to YouTube was interrupted.", status="network_interrupted") from error

    @staticmethod
    def _validate_session_url(value: str | None) -> str:
        if not value or len(value) > 4096:
            raise YouTubeRemoteError("YouTube did not return a valid resumable upload session.")
        parsed = urlsplit(value)
        if parsed.scheme != "https" or parsed.hostname != "www.googleapis.com" or parsed.port not in (None, 443) or parsed.username or parsed.password or parsed.path != "/upload/youtube/v3/videos":
            raise YouTubeRemoteError("YouTube returned an invalid resumable upload destination.")
        if not parse_qs(parsed.query).get("upload_id"):
            raise YouTubeRemoteError("YouTube returned an invalid resumable upload session.")
        return value

    def upload_managed_output(self, store, filename: str, metadata: dict, control) -> dict:
        if not store.is_managed_filename(filename):
            raise YouTubeValidationError("Select a managed ClipForge output.")
        token = self._access_token()
        try:
            handle = store.open_for_read(filename)
        except Exception as error:
            raise YouTubeValidationError("The selected managed output is unavailable.") from error
        with _closing_handle(handle):
            size = handle.size_bytes
            if size <= 0 or size > MAX_OUTPUT_BYTES:
                raise YouTubeValidationError("The managed output exceeds the supported upload size.")
            handle.file.seek(0)
            control.raise_if_cancelled()
            request_body = {
                "snippet": {
                    "title": metadata["title"],
                    "description": metadata["description"],
                    "tags": metadata["tags"],
                    "categoryId": metadata["category_id"],
                },
                "status": {"privacyStatus": metadata.get("visibility", "private")},
            }
            init_url = f"https://www.googleapis.com/upload/youtube/v3/videos?{urlencode({'uploadType': 'resumable', 'part': 'snippet,status', 'notifySubscribers': 'false'})}"
            init = Request(
                init_url,
                data=json.dumps(request_body, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json; charset=UTF-8",
                    "X-Upload-Content-Length": str(size),
                    "X-Upload-Content-Type": "video/mp4",
                },
                method="POST",
            )
            with self._api_request(init) as response:
                session_url = self._validate_session_url(response.headers.get("Location"))
                response.read(MAX_UPLOAD_RESPONSE_BYTES)

            offset = 0
            retries = 0
            while offset < size:
                control.raise_if_cancelled()
                handle.file.seek(offset)
                chunk = handle.file.read(min(UPLOAD_CHUNK_BYTES, size - offset))
                if not chunk:
                    raise YouTubeRemoteError("The managed output changed during upload.")
                end = offset + len(chunk) - 1
                if end + 1 == size and not control.begin_commit("finalizing_youtube_upload"):
                    control.raise_if_cancelled()
                    raise YouTubeRemoteError("The upload could not safely enter its finalization stage.")
                request = Request(
                    session_url,
                    data=chunk,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "video/mp4",
                        "Content-Length": str(len(chunk)),
                        "Content-Range": f"bytes {offset}-{end}/{size}",
                    },
                    method="PUT",
                )
                try:
                    response = self._api_request(request)
                except YouTubeRemoteError:
                    retries += 1
                    if retries > 3:
                        raise
                    probe = Request(session_url, data=b"", headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Length": "0",
                        "Content-Range": f"bytes */{size}",
                    }, method="PUT")
                    response = self._api_request(probe)
                with response:
                    if response.code in {200, 201}:
                        result = _response_json(response, MAX_UPLOAD_RESPONSE_BYTES)
                        video_id = result.get("id")
                        if not isinstance(video_id, str) or not VIDEO_ID_PATTERN.fullmatch(video_id):
                            raise YouTubeRemoteError("YouTube accepted the transfer but returned an invalid video reference.")
                        control.report_progress(100, "upload_accepted")
                        control.update_result_metadata({
                            "upload_status": "accepted_by_youtube_processing_unconfirmed",
                            "youtube_video_id": video_id,
                            "youtube_url": f"https://www.youtube.com/watch?v={video_id}",
                        })
                        return filename
                    if response.code != 308:
                        raise YouTubeRemoteError("YouTube returned an unexpected resumable upload response.")
                    range_header = response.headers.get("Range")
                    response.read(MAX_UPLOAD_RESPONSE_BYTES)
                    if range_header:
                        match = re.fullmatch(r"bytes=0-(\d+)", range_header)
                        if not match:
                            raise YouTubeRemoteError("YouTube returned an invalid upload progress range.")
                        next_offset = int(match.group(1)) + 1
                    else:
                        next_offset = 0
                    if next_offset < offset or next_offset > size:
                        raise YouTubeRemoteError("YouTube returned an invalid upload progress range.")
                    offset = next_offset
                    control.report_progress(min(99, offset * 100 / size), "uploading")
                    retries = 0
            raise YouTubeRemoteError("The resumable upload ended without a completion response.")


class _closing_handle:
    def __init__(self, handle):
        self.handle = handle

    def __enter__(self):
        return self.handle

    def __exit__(self, *_):
        self.handle.close()


def source_intake(service: YouTubeIntegrationService, url: str) -> dict:
    canonical_url, video_id = normalize_youtube_url(url)
    try:
        metadata = service.lookup_video(video_id)
    except YouTubeNotConfigured as error:
        return {
            "status": "metadata_unavailable",
            "acquisition_status": "unsupported_source",
            "canonical_url": canonical_url,
            "video_id": video_id,
            "metadata": None,
            "message": str(error),
        }
    except YouTubeRemoteError as error:
        return {
            "status": "metadata_unavailable",
            "acquisition_status": "unsupported_source",
            "canonical_url": canonical_url,
            "video_id": video_id,
            "metadata": None,
            "message": error.public_message,
        }
    if metadata is None:
        return {
            "status": "unavailable",
            "acquisition_status": "unsupported_source",
            "canonical_url": canonical_url,
            "video_id": video_id,
            "metadata": None,
            "message": "YouTube did not return an accessible video. It may be unavailable or restricted.",
        }
    return {
        "status": "metadata_retrieved",
        "acquisition_status": "unsupported_source",
        "canonical_url": canonical_url,
        "video_id": video_id,
        "metadata": metadata.__dict__,
        "message": "Official YouTube APIs do not provide a source video file for transcription. Use a local file you are authorized to process.",
    }
