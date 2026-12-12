from fastapi import FastAPI, HTTPException
from pathlib import Path
from app.services.video_service import get_video_info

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
  