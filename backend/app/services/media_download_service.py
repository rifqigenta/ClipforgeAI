"""Bounded direct-file downloads for media URLs that expose an authorized file."""

from __future__ import annotations

from email.message import Message
import http.client
import ipaddress
import os
from pathlib import Path, PurePosixPath
import socket
import ssl
import tempfile
import time
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit
from uuid import uuid4


MAX_DOWNLOAD_SECONDS = 10 * 60
SOCKET_TIMEOUT_SECONDS = 30
MAX_REDIRECTS = 5
CHUNK_BYTES = 64 * 1024
SUPPORTED_MEDIA_TYPES = {
    ".mp4": {"video/mp4"},
    ".mov": {"video/quicktime"},
    ".mkv": {"video/x-matroska", "video/matroska"},
    ".webm": {"video/webm"},
    ".avi": {"video/x-msvideo", "video/avi"},
    ".m4v": {"video/x-m4v", "video/mp4"},
}
YOUTUBE_HOSTS = {
    "youtube.com", "youtu.be", "youtube-nocookie.com", "googlevideo.com", "ytimg.com",
    "youtube.googleapis.com", "youtubei.googleapis.com",
}


class MediaDownloadError(ValueError):
    """Safe, user-facing URL download failure."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


def _validated_destination(value: str) -> tuple[str, int, list[str], str, str]:
    if not isinstance(value, str) or len(value) > 2048 or value.strip() != value:
        raise MediaDownloadError("Enter a valid HTTPS video file URL.", 422)
    try:
        parsed = urlsplit(value)
        hostname = (parsed.hostname or "").rstrip(".").lower()
        port = parsed.port if parsed.port is not None else 443
    except ValueError as error:
        raise MediaDownloadError("Enter a valid HTTPS video file URL.", 422) from error
    if (
        parsed.scheme.lower() != "https" or not hostname or parsed.username or parsed.password
        or parsed.fragment or port != 443 or "\\" in parsed.netloc
    ):
        raise MediaDownloadError("Use an HTTPS video file URL without credentials or a custom port.", 422)
    if hostname in YOUTUBE_HOSTS or any(hostname.endswith(f".{domain}") for domain in YOUTUBE_HOSTS):
        raise MediaDownloadError("YouTube does not provide a source video download through its official API. Import an authorized local file instead.", 422)
    try:
        literal = ipaddress.ip_address(hostname)
        addresses = [literal.compressed]
    except ValueError:
        try:
            hostname = hostname.encode("idna").decode("ascii")
        except UnicodeError as error:
            raise MediaDownloadError("The video host name is invalid.", 422) from error
        try:
            addresses = sorted({item[4][0] for item in socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)})
        except OSError as error:
            raise MediaDownloadError("The video host could not be resolved.") from error
    if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
        raise MediaDownloadError("The video URL resolves to a restricted network address.")
    target = urlunsplit(("https", parsed.netloc, parsed.path or "/", parsed.query, ""))
    return hostname, port, addresses, target, parsed.path


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, addresses: list[str], timeout: float):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._validated_addresses = addresses

    def connect(self):
        error = None
        for address in self._validated_addresses:
            raw = None
            try:
                raw = socket.create_connection((address, self.port), self.timeout)
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
                return
            except OSError as caught:
                if raw is not None:
                    raw.close()
                error = caught
        raise error or OSError("Could not connect securely to video host.")


def _filename_metadata(url_path: str, content_disposition: str | None, content_type: str) -> tuple[str, str]:
    supplied_name = ""
    if content_disposition:
        message = Message()
        message["content-disposition"] = content_disposition
        supplied_name = message.get_filename() or ""
    supplied_name = unquote(PurePosixPath(supplied_name.replace("\\", "/")).name)
    path_name = unquote(PurePosixPath(url_path).name)
    candidate = supplied_name or path_name
    suffix = Path(candidate).suffix.lower()
    mime = content_type.split(";", 1)[0].strip().lower()
    if suffix not in SUPPORTED_MEDIA_TYPES:
        matches = [extension for extension, content_types in SUPPORTED_MEDIA_TYPES.items() if mime in content_types]
        if len(matches) == 1:
            suffix = matches[0]
    if suffix not in SUPPORTED_MEDIA_TYPES:
        raise MediaDownloadError("The URL does not identify a supported video file format.", 415)
    if mime not in SUPPORTED_MEDIA_TYPES[suffix] and mime != "application/octet-stream":
        raise MediaDownloadError("The server response is not a supported video file.", 415)
    title = Path(candidate).stem if candidate else ""
    title = "".join(character for character in title if ord(character) >= 32).strip()[:180]
    return suffix, title or "Downloaded source video"


def _open_response(url: str, deadline: float, redirects_left: int):
    host, port, addresses, normalized, url_path = _validated_destination(url)
    parsed = urlsplit(normalized)
    connection = _PinnedHTTPSConnection(host, port, addresses, timeout=min(SOCKET_TIMEOUT_SECONDS, max(1.0, deadline - time.monotonic())))
    path = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
    try:
        host_header = f"[{host}]" if ":" in host else host
        connection.request("GET", path, headers={"Host": host_header, "Accept": "video/*, application/octet-stream", "Accept-Encoding": "identity", "User-Agent": "ClipForge-local/1.0", "Connection": "close"})
        response = connection.getresponse()
        if response.status in {301, 302, 303, 307, 308}:
            location = response.getheader("Location")
            response.close()
            connection.close()
            if redirects_left <= 0 or not location:
                raise MediaDownloadError("The video server returned too many or invalid redirects.")
            return _open_response(urljoin(normalized, location), deadline, redirects_left - 1)
        if response.status != 200:
            raise MediaDownloadError(f"The video server returned HTTP {response.status}.")
        return connection, response, url_path
    except MediaDownloadError:
        connection.close()
        raise
    except (OSError, http.client.HTTPException, ssl.SSLError, TimeoutError, UnicodeError) as error:
        connection.close()
        raise MediaDownloadError("The video download failed or timed out.") from error


def download_video(url: str, workspace: Path, *, maximum_bytes: int, get_video_duration, has_video_stream) -> dict:
    """Download an ordinary HTTPS video file into the media workspace and publish it."""
    deadline = time.monotonic() + MAX_DOWNLOAD_SECONDS
    try:
        workspace.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise MediaDownloadError("The configured media workspace is unavailable.", 500) from error
    connection, response, url_path = _open_response(url, deadline, MAX_REDIRECTS)
    temporary_path: Path | None = None
    try:
        raw_length = response.getheader("Content-Length")
        if raw_length is not None:
            try:
                declared_length = int(raw_length)
            except ValueError as error:
                raise MediaDownloadError("The video server returned an invalid file size.") from error
            if declared_length <= 0 or declared_length > maximum_bytes:
                raise MediaDownloadError("The video exceeds the configured media size limit or is empty.", 413)
        content_type = response.getheader("Content-Type", "application/octet-stream")
        suffix, title = _filename_metadata(url_path, response.getheader("Content-Disposition"), content_type)
        descriptor, temporary_name = tempfile.mkstemp(prefix=".clipforge-download-", suffix=".partial", dir=workspace)
        temporary_path = Path(temporary_name)
        total = 0
        with os.fdopen(descriptor, "wb") as output:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MediaDownloadError("The video download timed out.")
                if connection.sock is not None:
                    connection.sock.settimeout(min(SOCKET_TIMEOUT_SECONDS, remaining))
                chunk = response.read(CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > maximum_bytes:
                    raise MediaDownloadError("The video exceeds the configured media size limit.", 413)
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        if total == 0 or (raw_length is not None and total != declared_length):
            raise MediaDownloadError("The downloaded video is incomplete.", 422)
        try:
            duration = get_video_duration(str(temporary_path))
            if not has_video_stream(str(temporary_path)):
                raise MediaDownloadError("The downloaded file does not contain a video stream.", 422)
        except RuntimeError as error:
            raise MediaDownloadError("The downloaded file is not a readable video.", 422) from error
        filename = f"{uuid4().hex}{suffix}"
        os.link(temporary_path, workspace / filename)
        safe_url = urlunsplit(("https", urlsplit(url).netloc, urlsplit(url).path, "", ""))
        return {"filename": filename, "title": title, "duration_seconds": duration, "size_bytes": total, "source_url": safe_url}
    except MediaDownloadError:
        raise
    except (OSError, http.client.HTTPException, ssl.SSLError, TimeoutError, UnicodeError, ValueError) as error:
        raise MediaDownloadError("The video download failed or the file could not be saved.") from error
    finally:
        response.close()
        connection.close()
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
        # Caller registers only after this function succeeds, so publication occurs after validation.
        # A later catalog failure is cleaned by the route using the returned filename.
