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
from pathlib import Path
from typing import Callable


PROBE_TIMEOUT_SECONDS = 15
CLIP_TIMEOUT_SECONDS = 300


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


def get_video_info(path: str) -> dict:
    output = _run(
        ["ffprobe", "-v", "quiet", "-show_format", "-of", "json", path]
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


def create_clip(
    input_path: str,
    output_path: str,
    start: float,
    duration: float,
    vertical: bool = True,
    on_published: Callable[[os.stat_result], None] | None = None,
) -> str:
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
    if vertical:
        cmd += ["-vf", "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280"]
    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
        str(temp_output),
    ]
    try:
        try:
            _run(cmd, timeout=CLIP_TIMEOUT_SECONDS)
            if not temp_output.is_file() or temp_output.stat().st_size == 0:
                raise RuntimeError("Media processing produced no output.")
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
