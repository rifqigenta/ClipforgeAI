"""Acquire an accessible YouTube video through the configured Go downloader."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / ".env")
import re
import shutil
import subprocess
import tempfile
import time
from uuid import uuid4

from app.services.media_download_service import (
    SUPPORTED_MEDIA_TYPES,
    MediaDownloadError,
)
from app.services.youtube_service import YouTubeValidationError, normalize_youtube_url

MAX_YOUTUBE_DOWNLOAD_SECONDS = 10 * 60
DEFAULT_DOWNLOADER = "ytdl"


def _downloader_command() -> str:
    configured = os.environ.get("CLIPFORGE_YTDL_EXECUTABLE", DEFAULT_DOWNLOADER).strip()
    if not configured:
        raise MediaDownloadError(
            "YouTube acquisition is unavailable because CLIPFORGE_YTDL_EXECUTABLE is empty.",
            503,
        )
    executable = (
        shutil.which(configured) if not Path(configured).is_absolute() else configured
    )
    if not executable or not Path(executable).is_file():
        raise MediaDownloadError(
            "YouTube acquisition is unavailable because the Go downloader executable was not found. "
            "Build cmd/ytdl and configure CLIPFORGE_YTDL_EXECUTABLE.",
            503,
        )
    return executable


def acquire_youtube_video(
    url: str,
    workspace: Path,
    *,
    maximum_bytes: int,
    get_video_duration,
    has_video_stream,
) -> dict:
    """Download one public video, validate it locally, then publish it to managed storage."""
    try:
        canonical_url, _ = normalize_youtube_url(url)
    except YouTubeValidationError as error:
        raise MediaDownloadError(
            "Enter a supported secure YouTube video URL.", 422
        ) from error

    executable = _downloader_command()
    started = time.monotonic()
    try:
        workspace.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix=".clipforge-youtube-", dir=workspace
        ) as temporary:
            output_dir = Path(temporary)
            try:
                result = subprocess.run(
                    [
                        executable,
                        "-url",
                        canonical_url,
                        "-out",
                        str(output_dir),
                        "-j",
                        "1",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=MAX_YOUTUBE_DOWNLOAD_SECONDS,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except subprocess.TimeoutExpired as error:
                raise MediaDownloadError(
                    "The YouTube video download exceeded the 10 minute time limit.", 408
                ) from error
            except OSError as error:
                raise MediaDownloadError(
                    "The configured Go downloader could not be started.", 503
                ) from error
            if result.returncode != 0:
                output = (result.stderr or result.stdout or "").lower()
                if any(
                    term in output
                    for term in (
                        "private video",
                        "members-only",
                        "sign in",
                        "login",
                        "age-restricted",
                        "not available",
                        "geo restricted",
                        "unavailable",
                    )
                ):
                    message = "YouTube reports that this video is restricted or unavailable to the unauthenticated downloader. Use a local upload or an authorized direct video file URL."
                else:
                    message = "The Go downloader could not acquire this YouTube video. It may be restricted or temporarily unavailable. Use a local upload or an authorized direct video file URL."
                raise MediaDownloadError(message, 422)
            if time.monotonic() - started > MAX_YOUTUBE_DOWNLOAD_SECONDS:
                raise MediaDownloadError(
                    "The YouTube video download exceeded the 10 minute time limit.", 408
                )

            candidates = [
                path
                for path in output_dir.iterdir()
                if path.is_file() and path.suffix.lower() in SUPPORTED_MEDIA_TYPES
            ]
            if len(candidates) != 1:
                raise MediaDownloadError(
                    "The Go downloader did not produce exactly one supported video file.",
                    422,
                )
            candidate = candidates[0]
            size = candidate.stat().st_size
            if size <= 0:
                raise MediaDownloadError("The downloaded YouTube video is empty.", 422)
            if size > maximum_bytes:
                raise MediaDownloadError(
                    "The YouTube video exceeds the configured media size limit.", 413
                )
            try:
                duration = get_video_duration(str(candidate))
                if not has_video_stream(str(candidate)):
                    raise MediaDownloadError(
                        "The downloaded YouTube file does not contain a video stream.",
                        422,
                    )
            except RuntimeError as error:
                raise MediaDownloadError(
                    "The downloaded YouTube file is not a readable video.", 422
                ) from error

            title = candidate.stem
            title = re.sub(r"\s+\[[A-Za-z0-9_-]{11}\]$", "", title).strip()
            title = " ".join(title.split())[:180] or "YouTube source video"
            filename = f"{uuid4().hex}{candidate.suffix.lower()}"
            os.replace(candidate, workspace / filename)
            return {
                "filename": filename,
                "title": title,
                "duration_seconds": duration,
                "size_bytes": size,
                "source_url": canonical_url,
            }
    except MediaDownloadError:
        raise
    except OSError as error:
        raise MediaDownloadError(
            "The configured media workspace is unavailable.", 500
        ) from error
