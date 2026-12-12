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
import subprocess


def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
    except subprocess.CalledProcessError as e:
        raise RuntimeError(e.stderr[-500:]) from e


def get_video_info(path: str) -> dict:
    return json.loads(_run(["ffprobe", "-v", "quiet", "-show_format", "-of", "json", path]))


def create_clip(input_path: str, output_path: str, start: float, duration: float, vertical: bool = True) -> str:
    cmd = ["ffmpeg", "-y", "-ss", str(start), "-i", input_path, "-t", str(duration)]
    if vertical:
        cmd += ["-vf", "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280"]
    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
        output_path,
    ]
    _run(cmd)
    return output_path