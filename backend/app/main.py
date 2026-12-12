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

from app.services.job_manager import (
    InProcessJobManager,
    JobManagerStopped,
    JobQueueFull,
)
from app.services.runtime_checks import check_media_tools
from app.services.media_paths import (
    MediaFileNotFound,
    MediaPathOutsideWorkspace,
    resolve_media_path,
)
from app.services.resource_limiter import media_resource_limiter
from app.services.transcription_service import transcribe_audio
from app.services.video_service import create_clip, get_video_duration, get_video_info

logger = logging.getLogger(__name__)
CLIPS_DIR = Path("storage/clips")
MEDIA_BUSY_MESSAGE = "Media processing is busy. Try again later."


@asynccontextmanager
async def lifespan(_: FastAPI):
    job_manager = InProcessJobManager()
    job_manager.start()
    app.state.clip_job_manager = job_manager
    try:
        try:
            versions = check_media_tools()
            logger.info("Media tools available: %s", "; ".join(versions.values()))
        except RuntimeError as error:
            logger.warning("Media tools unavailable: %s", error)

        yield
    finally:
        job_manager.shutdown()
        app.state.clip_job_manager = None


app = FastAPI(title="Clipper AI", version="0.1.0", lifespan=lifespan)


class PathRequest(BaseModel):
    input_path: str


class ClipRequest(PathRequest):
    start: float = Field(ge=0, allow_inf_nan=False)
    duration: float = Field(gt=0, le=90, allow_inf_nan=False)
    vertical: bool = True


def _resolve_input(path: str) -> Path:
    try:
        return resolve_media_path(path)
    except MediaPathOutsideWorkspace as error:
        raise HTTPException(
            400, "Media path must be inside the configured media workspace."
        ) from error
    except MediaFileNotFound as error:
        raise HTTPException(404, "Media file not found in the configured workspace.") from error
    except (OSError, RuntimeError) as error:
        raise HTTPException(500, "Media workspace is unavailable.") from error


def _validate_clip_request(req: ClipRequest) -> tuple[Path, float]:
    media_path = _resolve_input(req.input_path)
    try:
        media_duration = get_video_duration(str(media_path))
    except RuntimeError as error:
        raise HTTPException(500, "Unable to inspect video duration.") from error
    if req.start + req.duration > media_duration:
        raise HTTPException(422, "Clip interval must fit within the video duration.")
    return media_path, media_duration


def _get_job_manager() -> InProcessJobManager:
    manager = getattr(app.state, "clip_job_manager", None)
    if manager is None:
        raise HTTPException(503, "Clip job service is unavailable.")
    return manager


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.get("/video/info")
def video_info(path: str):
    media_path = _resolve_input(path)
    try:
        metadata = get_video_info(str(media_path))
    except RuntimeError as error:
        raise HTTPException(500, "Unable to read video metadata.") from error
    format_data = metadata.get("format")
    if isinstance(format_data, dict):
        format_data.pop("filename", None)
    return metadata


@app.post("/video/clip")
def video_clip(req: ClipRequest):
    with media_resource_limiter.try_acquire() as acquired:
        if not acquired:
            raise HTTPException(429, MEDIA_BUSY_MESSAGE)
        media_path, _ = _validate_clip_request(req)
        CLIPS_DIR.mkdir(parents=True, exist_ok=True)
        output = str(CLIPS_DIR / f"{uuid.uuid4().hex[:8]}.mp4")
        try:
            create_clip(str(media_path), output, req.start, req.duration, req.vertical)
        except RuntimeError as error:
            raise HTTPException(500, "Video clip processing failed.") from error
    return {"output": Path(output).name}


@app.post("/jobs/clips", status_code=202)
def submit_clip_job(req: ClipRequest):
    manager = _get_job_manager()
    try:
        reservation = manager.reserve()
    except JobQueueFull as error:
        raise HTTPException(429, "Clip job queue is full. Try again later.") from error
    except JobManagerStopped as error:
        raise HTTPException(503, "Clip job service is unavailable.") from error

    def render_clip() -> str:
        with media_resource_limiter.acquire():
            # Revalidate when execution begins in case the media changed while queued.
            media_path, _ = _validate_clip_request(req)
            CLIPS_DIR.mkdir(parents=True, exist_ok=True)
            output = CLIPS_DIR / f"{uuid.uuid4().hex[:8]}.mp4"
            create_clip(str(media_path), str(output), req.start, req.duration, req.vertical)
            return output.name

    try:
        with media_resource_limiter.acquire():
            _validate_clip_request(req)
        return manager.submit_reserved(
            reservation,
            render_clip,
            error_message="Video clip processing failed.",
        )
    except JobQueueFull as error:
        manager.release(reservation)
        raise HTTPException(429, "Clip job queue is full. Try again later.") from error
    except JobManagerStopped as error:
        manager.release(reservation)
        raise HTTPException(503, "Clip job service is unavailable.") from error
    except BaseException:
        manager.release(reservation)
        raise


@app.get("/jobs/{job_id}")
def get_clip_job(job_id: str):
    job = _get_job_manager().get(job_id)
    if job is None:
        raise HTTPException(404, "Clip job not found.")
    return job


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
    media_path = _resolve_input(req.input_path)
    with media_resource_limiter.try_acquire() as acquired:
        if not acquired:
            raise HTTPException(429, MEDIA_BUSY_MESSAGE)
        try:
            return transcribe_audio(str(media_path), hotwords=req.hotwords)
        except Exception as error:
            logger.exception("Transcription error")
            raise HTTPException(500, "Transcription failed.") from error
