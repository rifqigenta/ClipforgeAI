import json
import subprocess

def get_video_info(file_path: str) -> dict:
  command = [
    "ffprobe",
    "-v", "quiet", 
    "-show_format",
    "-of", "json",
    file_path
  ]
  
  result = subprocess.run(
    command,
    capture_output=True,
    text=True,
    check=True
  )
  
  return json.loads(result.stdout)

def create_clip (
  input_path: str,
  output_path: str,
  start: float,
  duration: float
): 
  command = [
    "ffmpeg",
    "-y",
    "-ss", str(start),
    "-i", input_path,
    "-t", str(duration),
    "-c:v", "libx264",
    "-c:a", "aac",
    output_path
  ]
  
  subprocess.run(
    command,
    capture_output=True,
    text=True,
    check=True
  )
  
  return output_path

def convert_to_vertical(input_path: str, output_path: str):
  command = [
        "ffmpeg",
        "-y",
        "-i", input_path,
        "-vf",
        "scale=720:1280:force_original_aspect_ratio=increase,"
        "crop=720:1280",
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-crf", "28",
        "-c:a", "aac",
        "-b:a", "128k",
        output_path
  ]
  
  subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=True
    )

  return output_path