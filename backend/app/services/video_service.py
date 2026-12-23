# import json
# import subprocess

# def get_video_info(file_path: str) -> dict:
#   command = [
#     "ffprobe",
#     "-v", "quiet", 
#     "-show_format",
#     "-of", "json",
#     file_path
#   ]
  
#   result = subprocess.run(
#     command,
#     capture_output=True,
#     text=True,
#     check=True
#   )
  
#   return json.loads(result.stdout)

# def create_clip (
#   input_path: str,
#   output_path: str,
#   start: float,
#   duration: float
# ): 
#   command = [
#     "ffmpeg",
#     "-y",
#     "-ss", str(start),
#     "-i", input_path,
#     "-t", str(duration),
#     "-c:v", "libx264",
#     "-c:a", "aac",
#     output_path
#   ]
  
#   subprocess.run(
#     command,
#     capture_output=True,
#     text=True,
#     check=True
#   )
  
#   return output_path

# def convert_to_vertical(input_path: str, output_path: str):
#   command = [
#         "ffmpeg",
#         "-y",
#         "-i", input_path,
#         "-vf",
#         "scale=720:1280:force_original_aspect_ratio=increase,"
#         "crop=720:1280",
#         "-c:v", "libx264",
#         "-preset", "ultrafast",
#         "-crf", "28",
#         "-c:a", "aac",
#         "-b:a", "128k",
#         output_path
#   ]
  
#   subprocess.run(
#         command,
#         capture_output=True,
#         text=True,
#         check=True
#     )

#   return output_path

import json
import math
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable


PROBE_TIMEOUT_SECONDS = 15
CLIP_TIMEOUT_SECONDS = 300
DEFAULT_MAX_RENDER_SIZE_MB = 512
MAX_CONFIGURED_RENDER_SIZE_MB = 8192
RENDER_SIZE_LIMIT_ENV = "CLIPFORGE_MAX_RENDER_SIZE_MB"
RENDER_SIZE_MONITOR_INTERVAL_SECONDS = 0.05
PROCESS_TERMINATE_GRACE_SECONDS = 5


def _configured_render_size_limit() -> int:
    configured = os.getenv(RENDER_SIZE_LIMIT_ENV)
    if configured is None:
        configured_mb = DEFAULT_MAX_RENDER_SIZE_MB
    else:
        try:
            configured_mb = int(configured)
        except ValueError as error:
            raise RuntimeError(f"{RENDER_SIZE_LIMIT_ENV} must be an integer number of MiB.") from error
        if not 1 <= configured_mb <= MAX_CONFIGURED_RENDER_SIZE_MB:
            raise RuntimeError(
                f"{RENDER_SIZE_LIMIT_ENV} must be between 1 and {MAX_CONFIGURED_RENDER_SIZE_MB} MiB."
            )
    return configured_mb * 1024 * 1024


MAX_RENDER_OUTPUT_BYTES = _configured_render_size_limit()


def _run(cmd: list[str], timeout: int = PROBE_TIMEOUT_SECONDS) -> str:
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
            timeout=timeout,
        )
        return result.stdout
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("Media operation timed out.") from error
    except FileNotFoundError as error:
        raise RuntimeError("Required media tool is unavailable.") from error
    except (subprocess.CalledProcessError, OSError) as error:
        raise RuntimeError("Media operation failed.") from error


def _stop_process(process: subprocess.Popen) -> None:
    """Stop and reap a running FFmpeg process after a limit or timeout."""
    try:
        if process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
            try:
                process.wait(timeout=PROCESS_TERMINATE_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
                process.wait()
    except OSError:
        # Preserve the sanitized rendering error; the OS may already have reaped it.
        pass


def _run_limited(
    cmd: list[str],
    *,
    timeout: int,
    output_path: Path,
    max_output_bytes: int,
) -> None:
    """Run FFmpeg while polling its temporary output and terminate on overflow."""
    process = None
    deadline = time.monotonic() + timeout
    try:
        process = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        while process.poll() is None:
            try:
                current_size = output_path.stat().st_size
            except FileNotFoundError:
                current_size = 0
            if current_size > max_output_bytes:
                _stop_process(process)
                process = None
                raise RuntimeError("Rendered video exceeds the configured size limit.")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _stop_process(process)
                process = None
                raise RuntimeError("Media operation timed out.")
            time.sleep(min(RENDER_SIZE_MONITOR_INTERVAL_SECONDS, remaining))

        return_code = process.wait()
        process = None
        try:
            final_size = output_path.stat().st_size
        except FileNotFoundError:
            final_size = 0
        if final_size > max_output_bytes:
            raise RuntimeError("Rendered video exceeds the configured size limit.")
        if return_code != 0:
            raise RuntimeError("Media operation failed.")
    except FileNotFoundError as error:
        raise RuntimeError("Required media tool is unavailable.") from error
    except RuntimeError:
        raise
    except OSError as error:
        raise RuntimeError("Media operation failed.") from error
    finally:
        if process is not None:
            _stop_process(process)


def get_video_info(path: str) -> dict:
    output = _run(
        ["ffprobe", "-v", "quiet", "-show_format", "-show_streams", "-of", "json", path]
    )
    try:
        return json.loads(output)
    except json.JSONDecodeError as error:
        raise RuntimeError("Could not read video metadata.") from error


def get_video_duration(path: str) -> float:
    output = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            path,
        ]
    )
    try:
        duration = float(output.strip())
    except ValueError as error:
        raise RuntimeError("Could not determine video duration.") from error
    if not math.isfinite(duration) or duration <= 0:
        raise RuntimeError("Could not determine video duration.")
    return duration


def has_video_stream(path: str) -> bool:
    output = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_type",
            "-of",
            "json",
            path,
        ]
    )
    try:
        payload = json.loads(output)
    except (json.JSONDecodeError, AttributeError) as error:
        raise RuntimeError("Could not inspect video streams.") from error
    if not isinstance(payload, dict) or not isinstance(payload.get("streams", []), list):
        raise RuntimeError("Could not inspect video streams.")
    streams = payload.get("streams", [])
    return any(isinstance(stream, dict) and stream.get("codec_type") == "video" for stream in streams)


def create_clip(
    input_path: str,
    output_path: str,
    start: float,
    duration: float,
    vertical: bool = True,
    on_published: Callable[[os.stat_result], None] | None = None,
    subtitle_path: str | None = None,
    max_output_bytes: int | None = None,
    preset: str = "veryfast",
    audio_filter: str | None = None,
) -> str:
    if max_output_bytes is not None and (
        isinstance(max_output_bytes, bool)
        or not isinstance(max_output_bytes, int)
        or max_output_bytes < 1
    ):
        raise ValueError("Maximum output size must be a positive integer number of bytes.")
    target = Path(output_path)
    if target.exists():
        raise RuntimeError("Output file already exists.")

    try:
        temp_fd, temp_name = tempfile.mkstemp(
            prefix=f".{target.stem}.",
            suffix=f".partial{target.suffix}",
            dir=target.parent,
        )
        os.close(temp_fd)
    except OSError as error:
        raise RuntimeError("Could not prepare video output.") from error

    temp_output = Path(temp_name)
    cmd = ["ffmpeg", "-y", "-ss", str(start), "-i", input_path, "-t", str(duration)]
    filters = []
    if vertical:
        filters.append("scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280")
    if subtitle_path is not None:
        filters.append(f"subtitles=filename='{_escape_filter_path(subtitle_path)}'")
    if filters:
        cmd += ["-vf", ",".join(filters)]
    cmd += ["-c:v", "libx264", "-preset", preset, "-crf", "23", "-pix_fmt", "yuv420p"]
    if audio_filter:
        cmd += ["-af", audio_filter]
    cmd += ["-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(temp_output)]
    try:
        try:
            if max_output_bytes is None:
                _run(cmd, timeout=CLIP_TIMEOUT_SECONDS)
            else:
                _run_limited(
                    cmd,
                    timeout=CLIP_TIMEOUT_SECONDS,
                    output_path=temp_output,
                    max_output_bytes=max_output_bytes,
                )
            if not temp_output.is_file() or temp_output.stat().st_size == 0:
                raise RuntimeError("Media processing produced no output.")
            if max_output_bytes is not None and temp_output.stat().st_size > max_output_bytes:
                raise RuntimeError("Rendered video exceeds the configured size limit.")
            # Linking publishes atomically and fails if another file already exists.
            os.link(temp_output, target)
            if on_published is not None:
                # The temporary inode is the exact inode linked to the final target.
                on_published(temp_output.stat())
        except FileExistsError as error:
            raise RuntimeError("Output file already exists.") from error
        except RuntimeError:
            raise
        except Exception as error:
            raise RuntimeError("Media operation failed.") from error
    finally:
        try:
            temp_output.unlink(missing_ok=True)
        except OSError:
            pass
    return output_path


def _escape_filter_path(path: str) -> str:
    """Escape a controlled subtitle filename for FFmpeg filtergraph parsing."""
    normalized = str(Path(path).resolve()).replace("\\", "/")
    for character in ("\\", "'", ":", ",", "[", "]", ";"):
        normalized = normalized.replace(character, "\\" + character)
    return normalized
