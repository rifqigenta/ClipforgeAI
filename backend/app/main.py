# from fastapi import FastAPI, HTTPException
# from pathlib import Path
# from app.services.video_service import get_video_info, create_clip, convert_to_vertical
# from app.services.transcription_service import transcribe_audio
# from pydantic import BaseModel, Field
# import subprocess
# import logging

# app = FastAPI(
#   title = "Clipper AI",
#   description = "Personal AI Podcast Clipping Engine",
#   version = "0.1.0"
# )

# logger = logging.getLogger(__name__)

# @app.get("/health")
# async def health_check():
#   return {
#     "status" : "healthy",
#     "app" : "Clipper AI"
#   }
  
# @app.get("/video/info")
# async def video_info(path: str):
#   if not Path(path).is_file():
#     raise HTTPException(
#       status_code=404,
#       detail="Video file not found"
#     )
    
#   try:
#     return {"metadata" : get_video_info(path)}
#   except Exception as error:
#     raise HTTPException(status_code=500, detail=str(error))
  
# class ClipRequest(BaseModel):
#   input_path: str
#   start: float = Field(ge=0)
#   duration: float = Field(gt=0, le=60)
  
# @app.post("/video/clip")
# async def create_video_clip(request: ClipRequest):
#   output_path = "storage/clips/output.mp4"
  
#   Path(output_path).parent.mkdir(
#     parents=True,
#     exist_ok=True
#   )
  
#   if not Path(request.input_path).is_file():
#     raise HTTPException(404, "Video not found")
  
#   try: 
#     create_clip(
#       request.input_path,
#       output_path,
#       request.start,
#       request.duration
#     )
#     return {"status" : "success", "output" : output_path}
#   except subprocess.CalledProcessError as error:
#         raise HTTPException(500, "Video processing failed")
      
# class VerticalRequest(BaseModel):
#     input_path: str


# @app.post("/video/vertical")
# async def make_vertical(request: VerticalRequest):
#     if not Path(request.input_path).is_file():
#         raise HTTPException(404, "Video not found")

#     output_path = "storage/clips/vertical.mp4"

#     try:
#         convert_to_vertical(request.input_path, output_path)
#         return {"status": "success", "output": output_path}
#     except subprocess.CalledProcessError:
#         raise HTTPException(500, "Conversion failed")
      
# @app.post("/video/transcribe")
# async def transcribe_video(request: VerticalRequest):
#   if not Path(request.input_path).is_file():
#     raise HTTPException(404, "Video not found")
  
#   try:
#     return transcribe_audio(request.input_path)
#   except Exception as error:
#     logger.exception("Transcription error")
#     raise HTTPException(status_code=500, detail=str(error))

import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from app.services.runtime_checks import check_media_tools
from app.services.transcription_service import transcribe_audio
from app.services.video_service import create_clip, get_video_info

logger = logging.getLogger(__name__)
CLIPS_DIR = Path("storage/clips")


@asynccontextmanager
async def lifespan(_: FastAPI):
    try:
        versions = check_media_tools()
        logger.info("Media tools available: %s", "; ".join(versions.values()))
    except RuntimeError as error:
        logger.warning("Media tools unavailable: %s", error)

    yield


app = FastAPI(title="Clipper AI", version="0.1.0", lifespan=lifespan)


class PathRequest(BaseModel):
    input_path: str


class ClipRequest(PathRequest):
    start: float = Field(ge=0)
    duration: float = Field(gt=0, le=90)
    vertical: bool = True


def _require_file(path: str) -> None:
    if not Path(path).is_file():
        raise HTTPException(404, "Video not found")


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.get("/video/info")
def video_info(path: str):
    _require_file(path)
    try:
        return get_video_info(path)
    except RuntimeError as e:
        raise HTTPException(500, str(e))


@app.post("/video/clip")
def video_clip(req: ClipRequest):
    _require_file(req.input_path)
    CLIPS_DIR.mkdir(parents=True, exist_ok=True)
    output = str(CLIPS_DIR / f"{uuid.uuid4().hex[:8]}.mp4")
    try:
        create_clip(req.input_path, output, req.start, req.duration, req.vertical)
    except RuntimeError as e:
        raise HTTPException(500, str(e))
    return {"output": output}


# @app.post("/video/transcribe")
# def video_transcribe(req: PathRequest):
#     _require_file(req.input_path)
#     try:
#         return transcribe_audio(req.input_path)
#     except Exception as e:
#         logger.exception("Transcription error")
#         raise HTTPException(500, str(e))

class TranscribeRequest(PathRequest):
    hotwords: str | None = None


@app.post("/video/transcribe")
def video_transcribe(req: TranscribeRequest):
    _require_file(req.input_path)
    try:
        return transcribe_audio(req.input_path, hotwords=req.hotwords)
    except Exception as e:
        logger.exception("Transcription error")
        raise HTTPException(500, str(e))