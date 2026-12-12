from fastapi import FastAPI, HTTPException
from pathlib import Path
from app.services.video_service import get_video_info, create_clip, convert_to_vertical
from pydantic import BaseModel, Field
import subprocess

app = FastAPI(
  title = "Clipper AI",
  description = "Personal AI Podcast Clipping Engine",
  version = "0.1.0"
)

@app.get("/health")
async def health_check():
  return {
    "status" : "healthy",
    "app" : "Clipper AI"
  }
  
@app.get("/video/info")
async def video_info(path: str):
  if not Path(path).is_file():
    raise HTTPException(
      status_code=404,
      detail="Video file not found"
    )
    
  try:
    return {"metadata" : get_video_info(path)}
  except Exception as error:
    raise HTTPException(status_code=500, detail=str(error))
  
class ClipRequest(BaseModel):
  input_path: str
  start: float = Field(ge=0)
  duration: float = Field(gt=0, le=60)
  
@app.post("/video/clip")
async def create_video_clip(request: ClipRequest):
  output_path = "storage/clips/output.mp4"
  
  Path(output_path).parent.mkdir(
    parents=True,
    exist_ok=True
  )
  
  if not Path(request.input_path).is_file():
    raise HTTPException(404, "Video not found")
  
  try: 
    create_clip(
      request.input_path,
      output_path,
      request.start,
      request.duration
    )
    return {"status" : "success", "output" : output_path}
  except subprocess.CalledProcessError as error:
        raise HTTPException(500, "Video processing failed")
      
class VerticalRequest(BaseModel):
    input_path: str


@app.post("/video/vertical")
async def make_vertical(request: VerticalRequest):
    if not Path(request.input_path).is_file():
        raise HTTPException(404, "Video not found")

    output_path = "storage/clips/vertical.mp4"

    try:
        convert_to_vertical(request.input_path, output_path)
        return {"status": "success", "output": output_path}
    except subprocess.CalledProcessError:
        raise HTTPException(500, "Conversion failed")