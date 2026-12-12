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