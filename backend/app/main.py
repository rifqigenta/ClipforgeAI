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

import asyncio
import logging
import os
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path, PureWindowsPath
from typing import Any, Literal
from urllib.parse import unquote

from fastapi import FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator
from starlette.responses import Response, StreamingResponse

from app.services.clip_storage import (
    ClipOutputBusy,
    ClipOutputNotFound,
    ClipOutputStore,
    ClipStorageUnavailable,
    InvalidByteRange,
    InvalidClipFilename,
    parse_byte_range,
)
from app.services.job_manager import (
    InProcessJobManager,
    JobManagerStopped,
    JobQueueFull,
)
from app.services.highlight_service import (
    MAX_TRANSCRIPT_SEGMENTS,
    HighlightConfig,
    TranscriptValidationError,
    analyze_transcript,
)
from app.services.render_service import (
    VERTICAL_HEIGHT,
    VERTICAL_WIDTH,
    render_prepared_vertical_clip,
)
from app.services.subtitle_service import (
    TEMPLATE_NAMES,
    SubtitleTemplateSettings,
    SubtitleValidationError,
    prepare_subtitles,
    render_ass,
)
from app.services.runtime_checks import check_media_tools
from app.services.media_paths import (
    MediaFileNotFound,
    MediaPathOutsideWorkspace,
    get_media_workspace,
    resolve_media_path,
)
from app.request_body_limits import (
    HIGHLIGHT_ANALYSIS_CONCURRENCY,
    MAX_HIGHLIGHT_REQUEST_BODY_BYTES,
    MAX_SMALL_API_REQUEST_BODY_BYTES,
    HighlightRequestBodyLimitMiddleware,
)
from app.services.resource_limiter import MediaResourceLimiter, media_resource_limiter
from app.services.transcription_service import transcribe_audio, validate_transcription_config
from app.services.video_service import create_clip, get_video_duration, get_video_info, has_video_stream

logger = logging.getLogger(__name__)
CLIPS_DIR = Path("storage/clips")
MEDIA_BUSY_MESSAGE = "Media processing is busy. Try again later."
clip_output_store = ClipOutputStore(lambda: CLIPS_DIR)
MEDIA_UPLOAD_LIMIT_ENV = "CLIPFORGE_MAX_UPLOAD_SIZE_MB"
DEFAULT_MEDIA_UPLOAD_LIMIT_MB = 1024
MAX_MEDIA_UPLOAD_LIMIT_MB = 8192


def _configured_upload_limit() -> int:
    value = os.getenv(MEDIA_UPLOAD_LIMIT_ENV, str(DEFAULT_MEDIA_UPLOAD_LIMIT_MB))
    try:
        limit_mb = int(value)
    except ValueError as error:
        raise RuntimeError(f"{MEDIA_UPLOAD_LIMIT_ENV} must be an integer MiB value.") from error
    if not 1 <= limit_mb <= MAX_MEDIA_UPLOAD_LIMIT_MB:
        raise RuntimeError(
            f"{MEDIA_UPLOAD_LIMIT_ENV} must be between 1 and {MAX_MEDIA_UPLOAD_LIMIT_MB} MiB."
        )
    return limit_mb * 1024 * 1024


MAX_MEDIA_UPLOAD_BYTES = _configured_upload_limit()
SUPPORTED_MEDIA_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}


class _LeasedStreamingResponse(StreamingResponse):
    def __init__(self, content, handle, **kwargs):
        self._handle = handle
        super().__init__(content, **kwargs)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._handle.close()


@asynccontextmanager
async def lifespan(_: FastAPI):
    try:
        cpu_threads = validate_transcription_config()
    except RuntimeError as error:
        logger.error("event=whisper_configuration_invalid reason=%s", error)
        raise
    logger.info(
        "event=whisper_configuration_validated model_source=%s cpu_threads=%d",
        "environment" if os.getenv("WHISPER_MODEL") else "default",
        cpu_threads,
    )
    job_manager = InProcessJobManager()
    job_manager.start()
    app.state.clip_job_manager = job_manager
    try:
        try:
            versions = check_media_tools()
            logger.info("event=media_tools_available versions=%r", versions)
        except RuntimeError as error:
            logger.warning("event=media_tools_unavailable reason=%s", error)

        retention_days = clip_output_store.configured_retention_days()
        if retention_days is not None:
            try:
                removed = clip_output_store.cleanup(retention_days)
                logger.info("event=clip_retention_cleanup removed=%d", removed)
            except ClipStorageUnavailable:
                logger.warning("event=clip_retention_cleanup_failed error_type=ClipStorageUnavailable")

        yield
    finally:
        job_manager.shutdown()
        app.state.clip_job_manager = None


app = FastAPI(title="Clipper AI", version="0.1.0", lifespan=lifespan)
highlight_analysis_limiter = MediaResourceLimiter(HIGHLIGHT_ANALYSIS_CONCURRENCY)
app.add_middleware(
    HighlightRequestBodyLimitMiddleware,
    max_bytes=MAX_HIGHLIGHT_REQUEST_BODY_BYTES,
    limiter=highlight_analysis_limiter,
    paths=(
        "/video/highlights", "/video/subtitles", "/jobs/renders",
        "/video/transcribe", "/video/clip", "/jobs/clips",
    ),
    limiter_paths=("/video/highlights", "/video/subtitles", "/jobs/renders"),
    path_limits={
        "/video/transcribe": MAX_SMALL_API_REQUEST_BODY_BYTES,
        "/video/clip": MAX_SMALL_API_REQUEST_BODY_BYTES,
        "/jobs/clips": MAX_SMALL_API_REQUEST_BODY_BYTES,
    },
)


class PathRequest(BaseModel):
    input_path: str


class ClipRequest(PathRequest):
    start: float = Field(ge=0, allow_inf_nan=False)
    duration: float = Field(gt=0, le=90, allow_inf_nan=False)
    vertical: bool = True


class HighlightAnalysisRequest(BaseModel):
    duration: float = Field(gt=0, allow_inf_nan=False)
    segments: list[Any] = Field(max_length=MAX_TRANSCRIPT_SEGMENTS)
    min_clip_duration: float = Field(default=10.0, gt=0, allow_inf_nan=False)
    target_clip_duration: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    max_clip_duration: float = Field(default=60.0, gt=0, le=90, allow_inf_nan=False)
    max_candidates: int = Field(default=5, ge=1, le=20)
    max_overlap_ratio: float = Field(default=0.55, ge=0, lt=1, allow_inf_nan=False)

    @field_validator(
        "duration",
        "min_clip_duration",
        "target_clip_duration",
        "max_clip_duration",
        "max_candidates",
        "max_overlap_ratio",
        mode="before",
    )
    @classmethod
    def reject_boolean_settings(cls, value):
        if isinstance(value, bool):
            raise ValueError("Boolean values are not valid highlight settings.")
        return value


class SubtitleRequest(BaseModel):
    transcription: dict[str, Any]
    clip_start: float = Field(default=0, ge=0, allow_inf_nan=False)
    clip_end: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    template_id: Literal["clean", "bold", "highlight"] = "clean"
    font_size: int = Field(default=48, ge=24, le=80)
    margin_vertical: int = Field(default=110, ge=40, le=320)
    margin_horizontal: int = Field(default=48, ge=20, le=120)
    text_color: str = Field(default="#FFFFFF", pattern=r"^#[0-9a-fA-F]{6}$")
    highlight_color: str = Field(default="#00D7FF", pattern=r"^#[0-9a-fA-F]{6}$")
    outline_width: int = Field(default=3, ge=0, le=6)
    background: bool = False
    background_color: str = Field(default="#101010", pattern=r"^#[0-9a-fA-F]{6}$")
    background_opacity: int = Field(default=65, ge=0, le=100)
    alignment: Literal[2, 5, 8] = 2

    @field_validator(
        "clip_start", "clip_end", "font_size", "margin_vertical", "margin_horizontal",
        "outline_width", "background_opacity",
        mode="before",
    )
    @classmethod
    def reject_boolean_subtitle_settings(cls, value):
        if isinstance(value, bool):
            raise ValueError("Boolean values are not valid subtitle settings.")
        return value

    @field_validator("background", mode="before")
    @classmethod
    def require_boolean_background(cls, value):
        if not isinstance(value, bool):
            raise ValueError("Subtitle background must be a boolean.")
        return value


class RenderJobRequest(SubtitleRequest):
    input_path: str
    clip_end: float = Field(gt=0, allow_inf_nan=False)


def _subtitle_settings(request: SubtitleRequest) -> SubtitleTemplateSettings:
    return SubtitleTemplateSettings(
        font_size=request.font_size,
        margin_vertical=request.margin_vertical,
        margin_horizontal=request.margin_horizontal,
        text_color=request.text_color,
        highlight_color=request.highlight_color,
        outline_width=request.outline_width,
        background=request.background,
        background_color=request.background_color,
        background_opacity=request.background_opacity,
        alignment=request.alignment,
    )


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


def _validate_upload_filename(filename: str | None) -> str:
    if not filename or len(filename) > 160 or filename.strip() != filename:
        raise HTTPException(422, "Choose a supported video file with a valid filename.")
    if (
        Path(filename).name != filename
        or PureWindowsPath(filename).name != filename
        or any(ord(character) < 32 or character in '<>:"/\\|?*' for character in filename)
    ):
        raise HTTPException(422, "The filename must not contain a path or reserved characters.")
    if Path(filename).suffix.lower() not in SUPPORTED_MEDIA_EXTENSIONS:
        raise HTTPException(415, "Supported video types are MP4, MOV, MKV, WebM, AVI, and M4V.")
    if Path(filename).stem.upper().split(".")[0] in {
        "CON", "PRN", "AUX", "NUL", *(f"COM{index}" for index in range(1, 10)),
        *(f"LPT{index}" for index in range(1, 10)),
    }:
        raise HTTPException(422, "This filename is reserved by Windows.")
    return filename


@app.post("/media", status_code=201)
async def upload_media(request: Request, x_filename: str | None = Header(default=None)):
    """Stream a user-selected video into the configured media workspace."""
    try:
        filename = _validate_upload_filename(unquote(x_filename) if x_filename else None)
    except (UnicodeError, ValueError) as error:
        raise HTTPException(422, "Choose a supported video file with a valid filename.") from error
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            declared_size = int(content_length)
        except ValueError as error:
            raise HTTPException(400, "Invalid upload content length.") from error
        if declared_size > MAX_MEDIA_UPLOAD_BYTES:
            raise HTTPException(413, "Upload exceeds the configured media size limit.")

    try:
        workspace = get_media_workspace()
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / filename
        if target.exists():
            raise HTTPException(409, "A media file with this name already exists in the workspace.")
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".clipforge-upload-", suffix=".partial", dir=workspace
        )
    except HTTPException:
        raise
    except (OSError, RuntimeError, ValueError) as error:
        raise HTTPException(500, "Media workspace is unavailable.") from error

    total = 0
    try:
        with os.fdopen(descriptor, "wb") as output:
            async for chunk in request.stream():
                total += len(chunk)
                if total > MAX_MEDIA_UPLOAD_BYTES:
                    raise HTTPException(413, "Upload exceeds the configured media size limit.")
                output.write(chunk)
        if total == 0:
            raise HTTPException(422, "The selected video file is empty.")
        temporary_path = Path(temporary_name)
        try:
            await asyncio.to_thread(get_video_duration, str(temporary_path))
            has_video = await asyncio.to_thread(has_video_stream, str(temporary_path))
        except RuntimeError as error:
            raise HTTPException(422, "The uploaded file is not a readable video.") from error
        if not has_video:
            raise HTTPException(422, "The uploaded file does not contain a video stream.")
        try:
            os.link(temporary_path, target)
        except FileExistsError as error:
            raise HTTPException(409, "A media file with this name already exists in the workspace.") from error
        temporary_path.unlink()
    except HTTPException:
        raise
    except OSError as error:
        raise HTTPException(500, "Unable to save the uploaded video.") from error
    finally:
        try:
            Path(temporary_name).unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove a temporary media upload file.")

    return {"input_path": filename, "size_bytes": total}


@app.post("/video/clip")
def video_clip(req: ClipRequest):
    with media_resource_limiter.try_acquire() as acquired:
        if not acquired:
            raise HTTPException(429, MEDIA_BUSY_MESSAGE)
        media_path, _ = _validate_clip_request(req)
        try:
            with clip_output_store.writing() as output:
                try:
                    create_clip(
                        str(media_path),
                        str(output),
                        req.start,
                        req.duration,
                        req.vertical,
                        on_published=lambda info: clip_output_store.record_published_identity(
                            output.name, info
                        ),
                    )
                except RuntimeError as error:
                    raise HTTPException(500, "Video clip processing failed.") from error
                filename = output.name
        except (ClipStorageUnavailable, InvalidClipFilename, ClipOutputBusy) as error:
            raise HTTPException(500, "Video clip processing failed.") from error
    return {"output": filename}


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
            with clip_output_store.writing() as output:
                create_clip(
                    str(media_path),
                    str(output),
                    req.start,
                    req.duration,
                    req.vertical,
                    on_published=lambda info: clip_output_store.record_published_identity(
                        output.name, info
                    ),
                )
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
    if job["status"] == "completed" and not clip_output_store.contains(
        job.get("output_filename", "")
    ):
        job.pop("output_filename", None)
    return job


def _stream_generated_clip(filename: str, range_header: str | None, attachment: bool):
    try:
        handle = clip_output_store.open_for_read(filename)
    except InvalidClipFilename as error:
        raise HTTPException(400, "Invalid clip filename.") from error
    except ClipOutputNotFound as error:
        raise HTTPException(404, "Generated clip not found.") from error
    except ClipOutputBusy as error:
        raise HTTPException(409, "Generated clip is currently being written.") from error
    except ClipStorageUnavailable as error:
        raise HTTPException(500, "Generated clip is unavailable.") from error

    try:
        requested_range = parse_byte_range(range_header, handle.size_bytes)
    except InvalidByteRange as error:
        handle.close()
        return Response(
            status_code=416,
            headers={
                "Accept-Ranges": "bytes",
                "Content-Range": f"bytes */{handle.size_bytes}",
            },
        )

    if requested_range is None:
        start, end = 0, handle.size_bytes - 1
        status_code = 200
    else:
        start, end = requested_range
        status_code = 206

    content_length = max(0, end - start + 1)

    async def stream_file():
        remaining = content_length
        try:
            await asyncio.to_thread(handle.file.seek, start)
            while remaining:
                chunk = await asyncio.to_thread(handle.file.read, min(64 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
        finally:
            handle.close()

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
        "Content-Disposition": (
            f'{"attachment" if attachment else "inline"}; filename="{filename}"'
        ),
    }
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{handle.size_bytes}"
    return _LeasedStreamingResponse(
        stream_file(),
        handle,
        status_code=status_code,
        media_type="video/mp4",
        headers=headers,
    )


@app.get("/clips")
def list_generated_clips(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    try:
        return clip_output_store.list_clips(limit=limit, offset=offset)
    except ClipStorageUnavailable as error:
        raise HTTPException(500, "Clip storage is unavailable.") from error


@app.get("/clips/{filename}/preview")
def preview_generated_clip(
    filename: str,
    range_header: str | None = Header(default=None, alias="Range"),
):
    return _stream_generated_clip(filename, range_header, attachment=False)


@app.get("/clips/{filename}/download")
def download_generated_clip(
    filename: str,
    range_header: str | None = Header(default=None, alias="Range"),
):
    return _stream_generated_clip(filename, range_header, attachment=True)


@app.delete("/clips/{filename}", status_code=204)
def delete_generated_clip(filename: str):
    try:
        clip_output_store.delete(filename)
    except InvalidClipFilename as error:
        raise HTTPException(400, "Invalid clip filename.") from error
    except ClipOutputNotFound as error:
        raise HTTPException(404, "Generated clip not found.") from error
    except ClipOutputBusy as error:
        raise HTTPException(409, "Generated clip is currently in use.") from error
    except ClipStorageUnavailable as error:
        raise HTTPException(500, "Unable to delete generated clip.") from error
    return Response(status_code=204)


@app.post("/clips/cleanup")
def cleanup_generated_clips():
    retention_days = clip_output_store.configured_retention_days()
    try:
        deleted = clip_output_store.cleanup(retention_days)
    except ClipStorageUnavailable as error:
        raise HTTPException(500, "Unable to clean generated clips.") from error
    return {
        "deleted": deleted,
        "retention_days": retention_days,
        "enabled": retention_days is not None,
    }


# @app.post("/video/transcribe")
# def video_transcribe(req: PathRequest):
#     _require_file(req.input_path)
#     try:
#         return transcribe_audio(req.input_path)
#     except Exception as e:
#         logger.exception("Transcription error")
#         raise HTTPException(500, str(e))

class TranscribeRequest(PathRequest):
    hotwords: str | None = Field(default=None, max_length=500)


@app.post("/video/transcribe")
def video_transcribe(req: TranscribeRequest):
    media_path = _resolve_input(req.input_path)
    with media_resource_limiter.try_acquire() as acquired:
        if not acquired:
            raise HTTPException(429, MEDIA_BUSY_MESSAGE)
        try:
            return transcribe_audio(str(media_path), hotwords=req.hotwords)
        except Exception as error:
            logger.error("event=transcription_failed error_type=%s", type(error).__name__)
            raise HTTPException(500, "Transcription failed.") from error


@app.post("/video/highlights")
def video_highlights(req: HighlightAnalysisRequest):
    """Rank explainable clip windows from an existing transcription response."""
    try:
        config = HighlightConfig(
            min_duration=req.min_clip_duration,
            target_duration=req.target_clip_duration,
            max_duration=req.max_clip_duration,
            max_candidates=req.max_candidates,
            max_overlap_ratio=req.max_overlap_ratio,
        )
        return analyze_transcript(
            {"duration": req.duration, "segments": req.segments},
            config=config,
        )
    except TranscriptValidationError as error:
        raise HTTPException(422, str(error)) from error


def _validate_render_source(input_path: str, clip_start: float, clip_end: float) -> Path:
    media_path = _resolve_input(input_path)
    try:
        source_duration = get_video_duration(str(media_path))
    except RuntimeError as error:
        raise HTTPException(500, "Unable to inspect video duration.") from error
    if (
        clip_start < 0
        or clip_end <= clip_start
        or clip_end > source_duration
        or clip_end - clip_start > 90
    ):
        raise HTTPException(422, "Render interval must fit within the video and be at most 90 seconds.")
    return media_path


def _validate_render_job(request: RenderJobRequest):
    media_path = _validate_render_source(
        request.input_path, request.clip_start, request.clip_end
    )
    settings = _subtitle_settings(request)
    try:
        document = prepare_subtitles(
            request.transcription,
            clip_start=request.clip_start,
            clip_end=request.clip_end,
        )
        render_ass(document, request.template_id, settings)
    except SubtitleValidationError as error:
        raise HTTPException(422, str(error)) from error
    return media_path, document, settings


@app.post("/video/subtitles")
def video_subtitles(request: SubtitleRequest):
    """Return bounded SRT and structured cues from supplied transcription data."""
    settings = _subtitle_settings(request)
    try:
        document = prepare_subtitles(
            request.transcription,
            clip_start=request.clip_start,
            clip_end=request.clip_end,
        )
        render_ass(document, request.template_id, settings)
        result = document.to_dict(request.template_id, settings)
    except SubtitleValidationError as error:
        raise HTTPException(422, str(error)) from error
    return result


@app.post("/jobs/renders", status_code=202)
def submit_render_job(request: RenderJobRequest):
    manager = _get_job_manager()
    try:
        reservation = manager.reserve()
    except JobQueueFull as error:
        raise HTTPException(429, "Render job queue is full. Try again later.") from error
    except JobManagerStopped as error:
        raise HTTPException(503, "Render job service is unavailable.") from error

    try:
        with media_resource_limiter.try_acquire() as acquired:
            if not acquired:
                raise HTTPException(429, MEDIA_BUSY_MESSAGE)
            _, document, settings = _validate_render_job(request)
        input_path = request.input_path
        clip_start = request.clip_start
        clip_end = request.clip_end
        template_id = request.template_id
        output_metadata = {
            "kind": "vertical_subtitled_render",
            "media_type": "video/mp4",
            "width": VERTICAL_WIDTH,
            "height": VERTICAL_HEIGHT,
            "duration": clip_end - clip_start,
            "clip_start": clip_start,
            "clip_end": clip_end,
            "template": {
                "id": template_id,
                "name": TEMPLATE_NAMES[template_id],
                "settings": {
                    "font_size": settings.font_size,
                    "margin_vertical": settings.margin_vertical,
                    "margin_horizontal": settings.margin_horizontal,
                    "text_color": settings.text_color,
                    "highlight_color": settings.highlight_color,
                    "outline_width": settings.outline_width,
                    "background": settings.background,
                    "background_color": settings.background_color,
                    "background_opacity": settings.background_opacity,
                    "alignment": settings.alignment,
                },
            },
            "subtitles": {
                "format": "ass",
                "mode": document.mode,
                "cue_count": len(document.cues),
                "warnings": [
                    {"code": code, "count": count}
                    for code, count in sorted(document.warnings.items())
                ],
            },
        }

        def render_job() -> str:
            with media_resource_limiter.acquire():
                media_path = _validate_render_source(input_path, clip_start, clip_end)
                with clip_output_store.writing() as output:
                    render_prepared_vertical_clip(
                        str(media_path),
                        str(output),
                        clip_start,
                        clip_end,
                        document,
                        template_id=template_id,
                        settings=settings,
                        on_published=lambda info: clip_output_store.record_published_identity(
                            output.name, info
                        ),
                    )
                    return output.name

        return manager.submit_reserved(
            reservation,
            render_job,
            error_message="Subtitle video rendering failed.",
            result_metadata=output_metadata,
        )
    except JobQueueFull as error:
        manager.release(reservation)
        raise HTTPException(429, "Render job queue is full. Try again later.") from error
    except JobManagerStopped as error:
        manager.release(reservation)
        raise HTTPException(503, "Render job service is unavailable.") from error
    except BaseException:
        manager.release(reservation)
        raise
