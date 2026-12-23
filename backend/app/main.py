import asyncio
import hashlib
import json
import logging
import math
import mimetypes
import os
import re
import sqlite3
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path, PureWindowsPath
from threading import Lock
from typing import Any, Literal
from urllib.parse import quote, unquote
from uuid import UUID

from app.request_body_limits import (
    HIGHLIGHT_ANALYSIS_CONCURRENCY,
    MAX_HIGHLIGHT_REQUEST_BODY_BYTES,
    MAX_SMALL_API_REQUEST_BODY_BYTES,
    HighlightRequestBodyLimitMiddleware,
)
from app.services.broll_service import MotionGraphic, create_broll_plan
from app.services.clip_analysis_service import (
    TranscriptValidationError as EditingAnalysisValidationError,
)
from app.services.clip_analysis_service import analyze_clip
from app.services.clip_storage import (
    ClipOutputBusy,
    ClipOutputNotFound,
    ClipOutputStore,
    ClipStorageUnavailable,
    InvalidByteRange,
    InvalidClipFilename,
    parse_byte_range,
)
from app.services.editing_configuration import (
    EditingConfiguration,
    configuration_for_variant,
)
from app.services.editing_director import select_style
from app.services.editing_render_service import (
    InvalidEditingInput,
    RendererUnavailable,
    ensure_renderer_available,
    run_editing_render,
    validate_source_clip,
)
from app.services.highlight_service import (
    MAX_TRANSCRIPT_SEGMENTS,
    HighlightConfig,
    TranscriptValidationError,
    analyze_transcript,
)
from app.services.job_manager import (
    InProcessJobManager,
    JobManagerStopped,
    JobQueueFull,
)
from app.services.managed_media import ManagedMediaCatalog
from app.services.media_asset_library import (
    AssetCategory,
    AssetMetadataUpdate,
    LocalAssetLibrary,
)
from app.services.media_download_service import MediaDownloadError, download_video
from app.services.media_paths import (
    MediaFileNotFound,
    MediaPathOutsideWorkspace,
    get_media_workspace,
    resolve_media_path,
)
from app.services.project_store import ProjectStore
from app.services.project_worker import ProjectDownloadWorker
from app.projects_api import router as projects_router
from app.services.render_service import (
    VERTICAL_HEIGHT,
    VERTICAL_WIDTH,
    render_prepared_vertical_clip,
)
from app.services.resource_limiter import MediaResourceLimiter, media_resource_limiter
from app.services.runtime_checks import check_media_tools
from app.services.sound_design_service import create_sound_design_plan
from app.services.style_registry import STYLE_FAMILIES
from app.services.subtitle_service import (
    TEMPLATE_NAMES,
    SubtitleTemplateSettings,
    SubtitleValidationError,
    prepare_subtitles,
    render_ass,
)
from app.services.transcription_result_store import TranscriptionResultStore
from app.services.transcription_service import (
    transcribe_audio,
    validate_transcription_config,
)
from app.services.video_service import (
    create_clip,
    get_video_duration,
    get_video_info,
    has_video_stream,
)
from app.services.youtube_acquisition import acquire_youtube_video
from app.services.youtube_service import (
    YouTubeAuthorizationError,
    YouTubeIntegrationService,
    YouTubeNotConfigured,
    YouTubeRemoteError,
    YouTubeValidationError,
    normalize_youtube_url,
    source_intake,
)
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictStr,
    field_validator,
)
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)

logger = logging.getLogger(__name__)
CLIPS_DIR = Path("storage/clips")
RENDERER_DIR = Path(__file__).resolve().parents[2] / "renderer"
MEDIA_BUSY_MESSAGE = "Media processing is busy. Try again later."


def _log_media_resource_rejection(operation: str) -> None:
    holders = media_resource_limiter.active_operations()
    if holders:
        active_operations = ",".join(name for name, _ in holders)
        oldest_seconds = max(age for _, age in holders)
    else:
        active_operations = "untracked"
        oldest_seconds = 0.0
    logger.warning(
        "event=media_resource_rejected operation=%s reason=permit_occupied active_operations=%s active_seconds=%.3f",
        operation,
        active_operations,
        oldest_seconds,
    )


clip_output_store = ClipOutputStore(lambda: CLIPS_DIR)
managed_media_catalog = ManagedMediaCatalog(get_media_workspace)
transcription_result_store = TranscriptionResultStore()
_media_download_lock = Lock()
asset_library = LocalAssetLibrary()
youtube_service = YouTubeIntegrationService()
_youtube_submission_lock = Lock()
_youtube_upload_submissions: dict[str, tuple[str, str]] = {}
MEDIA_UPLOAD_LIMIT_ENV = "CLIPFORGE_MAX_UPLOAD_SIZE_MB"
DEFAULT_MEDIA_UPLOAD_LIMIT_MB = 1024
MAX_MEDIA_UPLOAD_LIMIT_MB = 8192


def _configured_upload_limit() -> int:
    value = os.getenv(MEDIA_UPLOAD_LIMIT_ENV, str(DEFAULT_MEDIA_UPLOAD_LIMIT_MB))
    try:
        limit_mb = int(value)
    except ValueError as error:
        raise RuntimeError(
            f"{MEDIA_UPLOAD_LIMIT_ENV} must be an integer MiB value."
        ) from error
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
    database_path = Path(os.getenv("CLIPFORGE_PROJECT_DB", "storage/projects.sqlite3"))
    if not database_path.is_absolute():
        database_path = Path(__file__).resolve().parents[1] / database_path
    project_store = ProjectStore(database_path)
    project_store.migrate()
    app.state.project_store = project_store
    def project_downloader(url: str, directory: Path) -> dict:
        return acquire_youtube_video(url, directory, maximum_bytes=MAX_MEDIA_UPLOAD_BYTES,
                                     get_video_duration=get_video_duration, has_video_stream=has_video_stream)
    project_worker = ProjectDownloadWorker(project_store, get_media_workspace(), project_downloader, transcriber=transcribe_audio)
    app.state.project_worker = project_worker
    if os.getenv("CLIPFORGE_PROJECT_WORKER_ENABLED", "1").strip() != "0":
        project_worker.start()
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
                logger.warning(
                    "event=clip_retention_cleanup_failed error_type=ClipStorageUnavailable"
                )

        yield
    finally:
        project_worker.stop()
        job_manager.shutdown()
        app.state.clip_job_manager = None
        app.state.project_worker = None


app = FastAPI(title="Clipper AI", version="0.1.0", lifespan=lifespan)
app.include_router(projects_router)


@app.exception_handler(RequestValidationError)
async def sanitized_editing_validation_error(
    request: Request, error: RequestValidationError
):
    if request.url.path in {"/jobs/editing", "/editing/plan"}:
        fields = []
        for item in error.errors()[:12]:
            location = (
                ".".join(str(part) for part in item.get("loc", ()) if part != "body")
                or "request"
            )
            fields.append(
                {
                    "field": location[:160],
                    "reason": str(item.get("type", "invalid"))[:48],
                }
            )
        logger.warning(
            "event=editing_request_validation_failed path=%s fields=%s",
            request.url.path,
            ",".join(f"{item['field']}:{item['reason']}" for item in fields),
        )
        return JSONResponse(
            status_code=422,
            content={
                "detail": "Editing request failed field validation.",
                "fields": fields,
            },
        )
    if request.url.path.startswith("/youtube/"):
        return JSONResponse(
            status_code=422,
            content={"detail": "Invalid YouTube URL or upload details."},
        )
    return await request_validation_exception_handler(request, error)


highlight_analysis_limiter = MediaResourceLimiter(HIGHLIGHT_ANALYSIS_CONCURRENCY)
app.add_middleware(
    HighlightRequestBodyLimitMiddleware,
    max_bytes=MAX_HIGHLIGHT_REQUEST_BODY_BYTES,
    limiter=highlight_analysis_limiter,
    paths=(
        "/video/highlights",
        "/video/subtitles",
        "/jobs/renders",
        "/editing/direct",
        "/video/transcribe",
        "/video/clip",
        "/jobs/clips",
        "/jobs/editing",
        "/library/scan",
        "/library/metadata",
        "/youtube/source",
        "/youtube/uploads",
        "/youtube/acquire",
        "/media/import-url",
    ),
    limiter_paths=(
        "/video/highlights",
        "/video/subtitles",
        "/jobs/renders",
        "/editing/direct",
    ),
    path_limits={
        "/video/transcribe": MAX_SMALL_API_REQUEST_BODY_BYTES,
        "/video/clip": MAX_SMALL_API_REQUEST_BODY_BYTES,
        "/jobs/clips": MAX_SMALL_API_REQUEST_BODY_BYTES,
        "/jobs/editing": MAX_SMALL_API_REQUEST_BODY_BYTES,
        "/library/scan": 1024,
        "/library/metadata": 8192,
        "/youtube/source": 4096,
        "/youtube/acquire": 4096,
        "/youtube/uploads": 16384,
        "/media/import-url": 4096,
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


class EditingDirectorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transcription: dict[str, Any]
    clip_start: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    clip_end: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    highlight_metadata: dict[str, Any] | None = None
    speaker_count: int | None = Field(default=None, ge=1, le=20)
    emotional_tone: (
        Literal["calm", "excited", "serious", "sad", "angry", "warm", "humorous"] | None
    ) = None
    context_tags: list[str] | None = Field(default=None, max_length=16)

    @field_validator("clip_start", "clip_end", "speaker_count", mode="before")
    @classmethod
    def reject_boolean_director_settings(cls, value):
        if isinstance(value, bool):
            raise ValueError("Boolean values are not valid editing director settings.")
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
        "clip_start",
        "clip_end",
        "font_size",
        "margin_vertical",
        "margin_horizontal",
        "outline_width",
        "background_opacity",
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


class YouTubeSourceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: StrictStr = Field(min_length=1, max_length=2048)


class MediaURLImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: StrictStr = Field(min_length=1, max_length=2048)


class YouTubeAcquireRequest(YouTubeSourceRequest):
    confirm_rights: StrictBool


YOUTUBE_CATEGORY_IDS = {
    "1",
    "2",
    "10",
    "15",
    "17",
    "19",
    "20",
    "22",
    "23",
    "24",
    "25",
    "26",
    "27",
    "28",
    "29",
}


class YouTubeUploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    output_filename: StrictStr = Field(pattern=r"^[0-9a-f]{32}\.mp4$")
    title: StrictStr = Field(min_length=1, max_length=100)
    description: StrictStr = Field(default="", max_length=5000)
    tags: list[StrictStr] = Field(default_factory=list, max_length=30)
    category_id: StrictStr = "22"
    visibility: Literal["private", "unlisted", "public"] = "private"
    confirm_upload: StrictBool
    request_id: StrictStr = Field(min_length=36, max_length=36)

    @field_validator("title", "description", mode="before")
    @classmethod
    def validate_youtube_text(cls, value):
        if not isinstance(value, str) or any(
            ord(character) < 32 and character not in "\t\n\r" for character in value
        ):
            raise ValueError("Video text contains unsupported control characters.")
        return value.strip() if isinstance(value, str) else value

    @field_validator("tags")
    @classmethod
    def validate_youtube_tags(cls, values):
        normalized = []
        total = 0
        for value in values:
            tag = value.strip()
            if (
                not tag
                or len(tag) > 30
                or any(ord(character) < 32 for character in tag)
            ):
                raise ValueError("Tags must contain 1–30 printable characters.")
            if tag not in normalized:
                normalized.append(tag)
                total += len(tag) + 1
        if total > 500:
            raise ValueError("Combined tags must not exceed 500 characters.")
        return normalized

    @field_validator("category_id")
    @classmethod
    def validate_youtube_category(cls, value):
        if value not in YOUTUBE_CATEGORY_IDS:
            raise ValueError("Choose a supported YouTube category.")
        return value

    @field_validator("confirm_upload", mode="before")
    @classmethod
    def require_explicit_upload_confirmation(cls, value):
        if value is not True:
            raise ValueError("Confirm that you want to upload this video.")
        return value

    @field_validator("request_id")
    @classmethod
    def validate_request_id(cls, value):
        try:
            UUID(value)
        except ValueError as error:
            raise ValueError("Upload request ID is invalid.") from error
        return value.lower()


class EditingCaptionWord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: StrictStr = Field(max_length=100)
    start: float = Field(ge=0, strict=True, allow_inf_nan=False)
    end: float = Field(gt=0, strict=True, allow_inf_nan=False)
    keyword: StrictBool | None = None


class EditingCaptionCue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: StrictStr = Field(max_length=300)
    start: float = Field(ge=0, strict=True, allow_inf_nan=False)
    end: float = Field(gt=0, strict=True, allow_inf_nan=False)
    words: list[EditingCaptionWord] = Field(max_length=40)


class EditingJobRequest(BaseModel):
    """Editing render inputs; renderer paths and executable settings are server-owned."""

    model_config = ConfigDict(extra="forbid")

    input_clip_filename: StrictStr = Field(pattern=r"^[0-9a-f]{32}\.mp4$")
    source_start_seconds: float = Field(
        default=0, ge=0, strict=True, allow_inf_nan=False
    )
    duration_seconds: float = Field(ge=0.1, le=90, strict=True, allow_inf_nan=False)
    fps: Literal[24, 30, 60] = 30
    configuration: EditingConfiguration
    captions: list[EditingCaptionCue] = Field(default_factory=list, max_length=200)
    preferred_asset_tags: list[StrictStr] = Field(default_factory=list, max_length=12)
    avoid_asset_ids: list[StrictStr] = Field(default_factory=list, max_length=24)

    @field_validator("fps", mode="before")
    @classmethod
    def reject_boolean_fps(cls, value):
        if isinstance(value, bool):
            raise ValueError("Boolean values are not valid frame rates.")
        return value

    @field_validator("captions")
    @classmethod
    def validate_caption_ranges(cls, cues, info):
        duration = info.data.get("duration_seconds")
        for cue in cues:
            if duration is not None and cue.end > duration:
                raise ValueError("Caption timing must fit within the requested clip.")
            previous_end = cue.start
            for word in cue.words:
                if (
                    word.start < cue.start
                    or word.end > cue.end
                    or word.end <= word.start
                ):
                    raise ValueError("Caption word timing must fit within its cue.")
                if word.start < previous_end:
                    raise ValueError("Caption word timings must be ordered.")
                previous_end = word.end
        return cues

    @field_validator("preferred_asset_tags")
    @classmethod
    def validate_preferred_asset_tags(cls, tags):
        normalized = [tag.strip().lower() for tag in tags]
        if any(not re.fullmatch(r"[a-z0-9_-]{1,48}", tag) for tag in normalized) or len(
            set(normalized)
        ) != len(normalized):
            raise ValueError("Asset preference tags must be unique short identifiers.")
        return normalized

    @field_validator("avoid_asset_ids")
    @classmethod
    def validate_avoided_assets(cls, asset_ids):
        if any(
            not re.fullmatch(r"[0-9a-f]{32}", asset_id) for asset_id in asset_ids
        ) or len(set(asset_ids)) != len(asset_ids):
            raise ValueError("Avoided asset identifiers are invalid or duplicated.")
        return asset_ids


def _editing_plan_snapshot(request: EditingJobRequest):
    """Run the canonical planners and return only safe, catalog-backed display metadata."""
    assets = asset_library.available_approved_assets(limit=500)
    by_id = {asset["asset_id"]: asset for asset in assets}
    transcript_text = " ".join(cue.text for cue in request.captions)
    broll = create_broll_plan(
        text=transcript_text,
        duration=request.duration_seconds,
        style_family_id=request.configuration.style_family_id,
        strategy=request.configuration.b_roll_strategy,
        assets=assets,
        preferred_tags=request.preferred_asset_tags,
        avoid_asset_ids=set(request.avoid_asset_ids),
        segments=[
            {"text": cue.text, "start": cue.start, "end": cue.end}
            for cue in request.captions
        ],
    )
    sound = create_sound_design_plan(
        duration=request.duration_seconds,
        style_family_id=request.configuration.style_family_id,
        enabled=request.configuration.sound_design.enabled,
        assets=assets,
        preferred_tags=request.preferred_asset_tags,
        transition_preset=request.configuration.transition_preset,
    )

    def asset_summary(asset_id: str):
        asset = by_id.get(asset_id)
        if asset is None:
            return None
        return {
            "asset_id": asset["asset_id"],
            "category": asset["category"],
            "relative_path": asset["relative_path"],
            "description": asset["description"],
            "tags": asset["tags"],
            "rights_status": asset["rights_status"],
            "approved_for_use": asset["approved_for_use"],
        }

    display = EditingPlanResponse(
        broll=InspectedBrollPlanResponse(
            placements=[
                {
                    "asset_id": placement.asset_id,
                    "start": placement.start,
                    "duration": placement.duration,
                    "rationale": placement.rationale,
                    "relevance_basis": placement.relevance_basis,
                    "asset": asset_summary(placement.asset_id),
                    "availability": "available"
                    if placement.asset_id in by_id
                    else "unavailable",
                }
                for placement in broll.placements
            ],
            motion_graphics=list(broll.motion_graphics),
            rationale=broll.rationale,
            visual_analysis=broll.visual_analysis,
        ),
        sound_design=InspectedSoundPlanResponse(
            enabled=sound.enabled,
            duration=sound.duration,
            source_gain=sound.source_gain,
            layers=[
                {
                    "asset_id": layer.asset_id,
                    "role": layer.role,
                    "start": layer.start,
                    "duration": layer.duration,
                    "volume": layer.volume,
                    "fade_in": layer.fade_in,
                    "fade_out": layer.fade_out,
                    "duck_under_speech": layer.duck_under_speech,
                    "rationale": layer.rationale,
                    "asset": asset_summary(layer.asset_id),
                    "availability": "available"
                    if layer.asset_id in by_id
                    else "unavailable",
                }
                for layer in sound.layers
            ],
            ducking=sound.ducking,
            limiter=sound.limiter,
            rationale=sound.rationale,
        ),
    )
    return broll, sound, display.model_dump(mode="json")


class EditingStyleVariantResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    name: str
    description: str
    configuration: EditingConfiguration


class EditingStyleFamilyResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    name: str
    description: str
    default_variant_id: str
    variants: list[EditingStyleVariantResponse]


class EditingStylesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    families: list[EditingStyleFamilyResponse]


class PlannedAssetResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_id: str
    category: AssetCategory
    relative_path: str
    description: str
    tags: list[str]
    rights_status: str
    approved_for_use: bool


class PlannedFootageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_id: str
    start: float
    duration: float
    rationale: str
    relevance_basis: tuple[str, ...]
    asset: PlannedAssetResponse | None
    availability: Literal["available", "unavailable"]


class InspectedBrollPlanResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    placements: list[PlannedFootageResponse]
    motion_graphics: list[MotionGraphic]
    rationale: str
    visual_analysis: Literal["not_performed"]


class PlannedAudioLayerResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_id: str
    role: Literal["music", "ambience", "sfx"]
    start: float
    duration: float
    volume: float
    fade_in: float
    fade_out: float
    duck_under_speech: bool
    rationale: str
    asset: PlannedAssetResponse | None
    availability: Literal["available", "unavailable"]


class InspectedSoundPlanResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool
    duration: float
    source_gain: float
    layers: list[PlannedAudioLayerResponse]
    ducking: Literal["speech_sidechain", "none"]
    limiter: Literal["sample_peak_0_95"]
    rationale: str


class EditingPlanResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    broll: InspectedBrollPlanResponse
    sound_design: InspectedSoundPlanResponse


class AssetScanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category: AssetCategory | None = None


class AssetListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    assets: list[dict[str, Any]]
    limit: int


class AssetMetadataRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_id: StrictStr = Field(pattern=r"^[0-9a-f]{32}$")
    metadata: AssetMetadataUpdate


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
        raise HTTPException(
            404, "Media file not found in the configured workspace."
        ) from error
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


@app.post("/youtube/source")
def inspect_youtube_source(request: YouTubeSourceRequest):
    """Inspect a YouTube link using the official metadata API; never fetch its media URL."""
    try:
        return source_intake(youtube_service, request.url)
    except YouTubeValidationError as error:
        raise HTTPException(422, str(error)) from error


@app.get("/youtube/account")
def youtube_account_status():
    try:
        return youtube_service.account_status()
    except YouTubeNotConfigured:
        return {"configured": youtube_service.configured(), "connected": False}


@app.get("/youtube/connect")
def youtube_connect():
    try:
        return RedirectResponse(
            youtube_service.create_authorization_url(), status_code=302
        )
    except YouTubeNotConfigured as error:
        raise HTTPException(503, str(error)) from error
    except YouTubeRemoteError as error:
        raise HTTPException(
            429 if error.status == "busy" else 503, error.public_message
        ) from error


@app.get("/youtube/oauth/callback", response_class=HTMLResponse)
def youtube_oauth_callback(
    code: str | None = None, state: str | None = None, error: str | None = None
):
    code_verifier = youtube_service.consume_oauth_state(state)
    if not code_verifier:
        return HTMLResponse(
            "YouTube authorization state was invalid or expired. Return to ClipForge and try again.",
            status_code=400,
        )
    if error or not code:
        return HTMLResponse(
            "YouTube account connection was not completed. Return to ClipForge to retry.",
            status_code=400,
        )
    try:
        youtube_service.exchange_code(code, code_verifier)
    except (YouTubeAuthorizationError, YouTubeNotConfigured, YouTubeRemoteError):
        logger.warning("event=youtube_oauth_callback_failed")
        return HTMLResponse(
            "YouTube account connection failed. Return to ClipForge and reconnect.",
            status_code=400,
        )
    return HTMLResponse(
        "<!doctype html><meta charset='utf-8'><title>ClipForge connected</title>"
        "<p>YouTube is connected to ClipForge. You can close this window and return to the dashboard.</p>"
        "<script>window.close()</script>"
    )


@app.delete("/youtube/account", status_code=204)
def disconnect_youtube_account():
    try:
        youtube_service.disconnect()
    except YouTubeNotConfigured as error:
        raise HTTPException(503, str(error)) from error
    return Response(status_code=204)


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
        or any(
            ord(character) < 32 or character in '<>:"/\\|?*' for character in filename
        )
    ):
        raise HTTPException(
            422, "The filename must not contain a path or reserved characters."
        )
    if Path(filename).suffix.lower() not in SUPPORTED_MEDIA_EXTENSIONS:
        raise HTTPException(
            415, "Supported video types are MP4, MOV, MKV, WebM, AVI, and M4V."
        )
    if Path(filename).stem.upper().split(".")[0] in {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{index}" for index in range(1, 10)),
        *(f"LPT{index}" for index in range(1, 10)),
    }:
        raise HTTPException(422, "This filename is reserved by Windows.")
    return filename


@app.post("/media", status_code=201)
async def upload_media(request: Request, x_filename: str | None = Header(default=None)):
    """Stream a user-selected video into the configured media workspace."""
    try:
        filename = _validate_upload_filename(
            unquote(x_filename) if x_filename else None
        )
    except (UnicodeError, ValueError) as error:
        raise HTTPException(
            422, "Choose a supported video file with a valid filename."
        ) from error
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
            raise HTTPException(
                409, "A media file with this name already exists in the workspace."
            )
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".clipforge-upload-", suffix=".partial", dir=workspace
        )
    except HTTPException:
        raise
    except (OSError, RuntimeError, ValueError) as error:
        raise HTTPException(500, "Media workspace is unavailable.") from error

    total = 0
    published = False
    try:
        with os.fdopen(descriptor, "wb") as output:
            async for chunk in request.stream():
                total += len(chunk)
                if total > MAX_MEDIA_UPLOAD_BYTES:
                    raise HTTPException(
                        413, "Upload exceeds the configured media size limit."
                    )
                output.write(chunk)
        if total == 0:
            raise HTTPException(422, "The selected video file is empty.")
        temporary_path = Path(temporary_name)
        try:
            duration = await asyncio.to_thread(get_video_duration, str(temporary_path))
            has_video = await asyncio.to_thread(has_video_stream, str(temporary_path))
        except RuntimeError as error:
            raise HTTPException(
                422, "The uploaded file is not a readable video."
            ) from error
        if not has_video:
            raise HTTPException(
                422, "The uploaded file does not contain a video stream."
            )
        try:
            os.link(temporary_path, target)
            published = True
        except FileExistsError as error:
            raise HTTPException(
                409, "A media file with this name already exists in the workspace."
            ) from error
        temporary_path.unlink()
        managed_media_catalog.register(
            filename, title=Path(filename).stem, duration=duration
        )
    except HTTPException:
        raise
    except OSError as error:
        if published:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                logger.warning(
                    "Could not remove source media after catalog registration failed."
                )
        raise HTTPException(500, "Unable to save the uploaded video.") from error
    finally:
        try:
            Path(temporary_name).unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove a temporary media upload file.")

    return {"input_path": filename, "size_bytes": total}


@app.get("/media/sources")
def list_managed_sources():
    try:
        return {"sources": managed_media_catalog.list_sources()}
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(500, "Managed source media is unavailable.")


@app.post("/media/import-url", status_code=201)
def import_media_url(request: MediaURLImportRequest):
    """Import a direct HTTPS video file; platform extractors are intentionally unsupported."""
    if not _media_download_lock.acquire(blocking=False):
        raise HTTPException(
            429, "A source download is already in progress. Try again shortly."
        )
    published_filename = None
    try:
        imported = download_video(
            request.url,
            get_media_workspace(),
            maximum_bytes=MAX_MEDIA_UPLOAD_BYTES,
            get_video_duration=get_video_duration,
            has_video_stream=has_video_stream,
        )
        published_filename = imported["filename"]
        source = managed_media_catalog.register(
            imported["filename"],
            title=imported["title"],
            duration=imported["duration_seconds"],
            source_url=imported["source_url"],
            source_type="direct_download",
        )
        return source
    except MediaDownloadError as error:
        raise HTTPException(error.status_code, str(error)) from error
    except (OSError, RuntimeError, ValueError) as error:
        logger.warning(
            "event=downloaded_source_registration_failed error_type=%s",
            type(error).__name__,
        )
        if published_filename:
            try:
                (get_media_workspace() / published_filename).unlink(missing_ok=True)
            except OSError:
                logger.warning(
                    "Could not remove downloaded source after registration failed."
                )
        raise HTTPException(
            500, "Unable to register downloaded source media."
        ) from error
    finally:
        _media_download_lock.release()


@app.post("/youtube/acquire", status_code=201)
def acquire_youtube_source(request: YouTubeAcquireRequest):
    """Acquire one accessible video without cookies, account access, or restriction bypasses."""
    if not request.confirm_rights:
        raise HTTPException(
            422,
            "Confirm that you own this video or have permission to download and process it.",
        )
    try:
        normalize_youtube_url(request.url)
    except YouTubeValidationError as error:
        raise HTTPException(
            422, "Enter a supported secure YouTube video URL."
        ) from error
    if not _media_download_lock.acquire(blocking=False):
        raise HTTPException(
            429, "A source download is already in progress. Try again shortly."
        )
    published_filename = None
    try:
        imported = acquire_youtube_video(
            request.url,
            get_media_workspace(),
            maximum_bytes=MAX_MEDIA_UPLOAD_BYTES,
            get_video_duration=get_video_duration,
            has_video_stream=has_video_stream,
        )
        published_filename = imported["filename"]
        source = managed_media_catalog.register(
            imported["filename"],
            title=imported["title"],
            duration=imported["duration_seconds"],
            source_url=imported["source_url"],
            source_type="youtube_download",
        )
        return source
    except MediaDownloadError as error:
        raise HTTPException(error.status_code, str(error)) from error
    except (OSError, RuntimeError, ValueError) as error:
        logger.warning(
            "event=youtube_source_registration_failed error_type=%s",
            type(error).__name__,
        )
        if published_filename:
            try:
                (get_media_workspace() / published_filename).unlink(missing_ok=True)
            except OSError:
                logger.warning(
                    "Could not remove YouTube source after registration failed."
                )
        raise HTTPException(
            500, "Unable to register the acquired YouTube source media."
        ) from error
    finally:
        _media_download_lock.release()


@app.post("/video/clip")
def video_clip(req: ClipRequest):
    with media_resource_limiter.try_acquire("sync_clip") as acquired:
        if not acquired:
            _log_media_resource_rejection("sync_clip")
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
                        on_published=lambda info: (
                            clip_output_store.record_published_identity(
                                output.name, info
                            )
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
        with media_resource_limiter.acquire("clip_job_render"):
            # Revalidate when execution begins in case the media changed while queued.
            media_path, _ = _validate_clip_request(req)
            with clip_output_store.writing() as output:
                create_clip(
                    str(media_path),
                    str(output),
                    req.start,
                    req.duration,
                    req.vertical,
                    on_published=lambda info: (
                        clip_output_store.record_published_identity(output.name, info)
                    ),
                )
                return output.name

    try:
        with media_resource_limiter.acquire("clip_job_validation"):
            _validate_clip_request(req)
        return manager.submit_reserved(
            reservation,
            render_clip,
            error_message="Video clip processing failed.",
            result_metadata={
                "kind": "editing_base_clip",
                "source_input_path": req.input_path
                if req.input_path == Path(req.input_path).name
                else None,
                "source_start_seconds": req.start,
                "duration_seconds": req.duration,
            },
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


@app.post("/youtube/uploads", status_code=202)
def submit_youtube_upload(request: YouTubeUploadRequest):
    manager = _get_job_manager()
    account = youtube_service.account_status()
    if not account.get("configured"):
        raise HTTPException(
            503, "Configure YouTube OAuth on the backend before uploading."
        )
    if not account.get("connected"):
        raise HTTPException(409, "Connect a YouTube account before uploading.")

    try:
        with media_resource_limiter.try_acquire(
            "youtube_upload_validation"
        ) as acquired:
            if not acquired:
                _log_media_resource_rejection("youtube_upload_validation")
                raise HTTPException(429, MEDIA_BUSY_MESSAGE)
            handle = clip_output_store.open_for_read(request.output_filename)
            try:
                if handle.size_bytes <= 0 or handle.size_bytes > 512 * 1024 * 1024:
                    raise HTTPException(
                        422, "The selected output exceeds the supported upload size."
                    )
                duration = get_video_duration(
                    str(Path(CLIPS_DIR) / request.output_filename)
                )
                if not math.isfinite(duration) or duration <= 0 or duration > 90:
                    raise HTTPException(
                        422,
                        "YouTube uploads are limited to managed clips of 90 seconds or less.",
                    )
            finally:
                handle.close()
    except InvalidClipFilename as error:
        raise HTTPException(422, "Select a valid managed ClipForge output.") from error
    except ClipOutputNotFound as error:
        raise HTTPException(
            404, "The selected managed output is unavailable."
        ) from error
    except ClipOutputBusy as error:
        raise HTTPException(
            409, "The selected output is currently being written or streamed."
        ) from error
    except ClipStorageUnavailable as error:
        raise HTTPException(503, "Managed output storage is unavailable.") from error
    except RuntimeError as error:
        raise HTTPException(
            422, "The selected managed output could not be validated as a video."
        ) from error

    fingerprint_payload = request.model_dump(mode="json", exclude={"request_id"})
    fingerprint = hashlib.sha256(
        json.dumps(fingerprint_payload, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    with _youtube_submission_lock:
        existing = _youtube_upload_submissions.get(request.request_id)
        if existing is not None:
            previous_fingerprint, previous_job_id = existing
            if previous_fingerprint != fingerprint:
                raise HTTPException(
                    409,
                    "This upload request ID was already used for different details.",
                )
            previous = manager.get(previous_job_id)
            if previous is not None:
                return previous
        try:
            reservation = manager.reserve()
        except JobQueueFull as error:
            raise HTTPException(
                429, "The local job queue is full. Try again later."
            ) from error
        except JobManagerStopped as error:
            raise HTTPException(503, "The local job service is unavailable.") from error

        details = request.model_dump(mode="json")
        details.pop("request_id", None)
        details.pop("confirm_upload", None)

        def upload(control):
            control.set_stage("validating_managed_output")
            return youtube_service.upload_managed_output(
                clip_output_store,
                request.output_filename,
                details,
                control,
            )

        try:
            job = manager.submit_controlled_reserved(
                reservation,
                upload,
                error_message="YouTube upload failed safely.",
                result_metadata={
                    "kind": "youtube_upload",
                    "output_filename": request.output_filename,
                    "title": request.title,
                    "visibility": request.visibility,
                    "upload_status": "queued",
                },
            )
        except (JobQueueFull, JobManagerStopped) as error:
            manager.release(reservation)
            status_code = 429 if isinstance(error, JobQueueFull) else 503
            raise HTTPException(
                status_code, "The local job service cannot accept this upload."
            ) from error
        except BaseException:
            manager.release(reservation)
            raise
        _youtube_upload_submissions[request.request_id] = (fingerprint, job["job_id"])
        while len(_youtube_upload_submissions) > 1000:
            _youtube_upload_submissions.pop(next(iter(_youtube_upload_submissions)))
        return job


@app.post("/youtube/uploads/{job_id}/cancel")
def cancel_youtube_upload(job_id: str):
    manager = _get_job_manager()
    job = manager.get(job_id)
    if job is None or job.get("metadata", {}).get("kind") != "youtube_upload":
        raise HTTPException(404, "YouTube upload job not found.")
    result = manager.cancel(job_id)
    if result == "rejected":
        raise HTTPException(
            409,
            "Upload cancellation was rejected because the upload is no longer cancellable.",
        )
    return {"job_id": job_id, "status": "cancellation_requested"}


@app.get("/library/assets", response_model=AssetListResponse)
def list_library_assets(
    category: AssetCategory | None = None, limit: int = Query(default=200, ge=1, le=500)
):
    try:
        assets = asset_library.list_assets(category=category, limit=limit)
    except (OSError, sqlite3.Error, RuntimeError) as error:
        raise HTTPException(503, "Asset library is unavailable.") from error
    return {"assets": assets, "limit": limit}


@app.post("/library/scan")
def scan_library_assets(request: AssetScanRequest):
    with media_resource_limiter.try_acquire("asset_library_scan") as acquired:
        if not acquired:
            _log_media_resource_rejection("asset_library_scan")
            raise HTTPException(429, MEDIA_BUSY_MESSAGE)
        try:
            return asset_library.scan(request.category)
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        except (OSError, sqlite3.Error, RuntimeError) as error:
            raise HTTPException(503, "Asset library scan failed safely.") from error


@app.post("/library/metadata")
def update_library_asset_metadata(request: AssetMetadataRequest):
    try:
        asset = asset_library.update_metadata(request.asset_id, request.metadata)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except (OSError, sqlite3.Error, RuntimeError) as error:
        raise HTTPException(503, "Asset library is unavailable.") from error
    if asset is None:
        raise HTTPException(404, "Asset not found.")
    return asset


@app.post("/jobs/editing", status_code=202)
def submit_editing_job(request: EditingJobRequest):
    manager = _get_job_manager()
    if request.configuration.aspect_ratio != "9:16":
        raise HTTPException(
            422, "The current editing renderer supports only 9:16 output."
        )
    try:
        ensure_renderer_available(RENDERER_DIR)
    except RendererUnavailable as error:
        raise HTTPException(503, "Renderer unavailable.") from error
    try:
        reservation = manager.reserve()
    except JobQueueFull as error:
        raise HTTPException(
            429, "Editing render queue is full. Try again later."
        ) from error
    except JobManagerStopped as error:
        raise HTTPException(503, "Editing render service is unavailable.") from error

    try:
        with media_resource_limiter.try_acquire("editing_job_validation") as acquired:
            if not acquired:
                _log_media_resource_rejection("editing_job_validation")
                raise HTTPException(429, MEDIA_BUSY_MESSAGE)
            validate_source_clip(
                clip_output_store,
                CLIPS_DIR,
                request.input_clip_filename,
                request.source_start_seconds,
                request.duration_seconds,
            )
        job_request = request.model_dump(mode="json")
        broll_plan, sound_plan, plan_snapshot = _editing_plan_snapshot(request)
        job_request["broll_plan"] = broll_plan.model_dump(mode="json")
        job_request["sound_design_plan"] = sound_plan.model_dump(mode="json")
        metadata = {
            "kind": "remotion_editing_render",
            "media_type": "video/mp4",
            "width": 720,
            "height": 1280,
            "duration": request.duration_seconds,
            "fps": request.fps,
            "style_family_id": request.configuration.style_family_id,
            "style_variant_id": request.configuration.style_variant_id,
            "broll_placements": len(broll_plan.placements),
            "motion_graphics": len(broll_plan.motion_graphics),
            "sound_layers": len(sound_plan.layers),
            "broll_rationale": broll_plan.rationale,
            "sound_rationale": sound_plan.rationale,
            "editing_plan": plan_snapshot,
        }

        def render(control):
            return run_editing_render(
                control=control,
                limiter=media_resource_limiter,
                store=clip_output_store,
                clips_directory=CLIPS_DIR,
                renderer_root=RENDERER_DIR,
                request=job_request,
                asset_library=asset_library,
            )

        return manager.submit_controlled_reserved(
            reservation,
            render,
            error_message="Render failed.",
            result_metadata=metadata,
        )
    except InvalidEditingInput as error:
        manager.release(reservation)
        raise HTTPException(422, "Invalid input clip.") from error
    except JobQueueFull as error:
        manager.release(reservation)
        raise HTTPException(
            429, "Editing render queue is full. Try again later."
        ) from error
    except JobManagerStopped as error:
        manager.release(reservation)
        raise HTTPException(503, "Editing render service is unavailable.") from error
    except HTTPException:
        manager.release(reservation)
        raise
    except BaseException:
        manager.release(reservation)
        raise


@app.post("/jobs/{job_id}/cancel")
def cancel_editing_job(job_id: str):
    result = _get_job_manager().cancel(job_id)
    if result == "not_found":
        raise HTTPException(404, "Editing job not found.")
    if result == "rejected":
        raise HTTPException(
            409, "Cancellation rejected; the job is no longer cancellable."
        )
    return {"job_id": job_id, "status": "cancellation_requested"}


@app.get("/jobs/{job_id}/output")
def get_editing_job_output(
    job_id: str,
    range_header: str | None = Header(default=None, alias="Range"),
):
    job = _get_job_manager().get(job_id)
    if job is None:
        raise HTTPException(404, "Editing job not found.")
    if job.get("status") != "completed" or not job.get("output_filename"):
        raise HTTPException(409, "Editing output is not available yet.")
    if not clip_output_store.contains(job["output_filename"]):
        raise HTTPException(404, "Editing output is no longer available.")
    return _stream_generated_clip(job["output_filename"], range_header, attachment=True)


def _stream_generated_clip(filename: str, range_header: str | None, attachment: bool):
    try:
        handle = clip_output_store.open_for_read(filename)
    except InvalidClipFilename as error:
        raise HTTPException(400, "Invalid clip filename.") from error
    except ClipOutputNotFound as error:
        raise HTTPException(404, "Generated clip not found.") from error
    except ClipOutputBusy as error:
        raise HTTPException(
            409, "Generated clip is currently being written."
        ) from error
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
                chunk = await asyncio.to_thread(
                    handle.file.read, min(64 * 1024, remaining)
                )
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


@app.get("/media/{filename}/preview")
def preview_source_media(
    filename: str,
    range_header: str | None = Header(default=None, alias="Range"),
):
    """Stream one supported media-workspace filename for the Studio source player."""
    try:
        _validate_upload_filename(filename)
        path = _resolve_input(filename)
        source = path.open("rb")
        size = os.fstat(source.fileno()).st_size
    except HTTPException:
        raise
    except (OSError, RuntimeError, ValueError) as error:
        raise HTTPException(404, "Source media is unavailable.") from error
    try:
        requested_range = parse_byte_range(range_header, size)
    except InvalidByteRange:
        source.close()
        return Response(
            status_code=416,
            headers={"Accept-Ranges": "bytes", "Content-Range": f"bytes */{size}"},
        )
    if requested_range is None:
        start, end, status = 0, size - 1, 200
    else:
        start, end = requested_range
        status = 206
    content_length = max(0, end - start + 1)

    async def stream_source():
        remaining = content_length
        try:
            await asyncio.to_thread(source.seek, start)
            while remaining:
                chunk = await asyncio.to_thread(source.read, min(64 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
        finally:
            source.close()

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(filename, safe='')}",
    }
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(
        stream_source(),
        status_code=status,
        media_type=mimetypes.guess_type(filename)[0] or "video/mp4",
        headers=headers,
    )


@app.get("/media/{filename}/info")
def source_media_info(filename: str):
    """Return verified technical properties for one managed workspace source."""
    try:
        _validate_upload_filename(filename)
        path = _resolve_input(filename)
        metadata = get_video_info(str(path))
    except HTTPException:
        raise
    except (OSError, RuntimeError, ValueError) as error:
        raise HTTPException(404, "Source media metadata is unavailable.") from error
    streams = metadata.get("streams")
    streams = streams if isinstance(streams, list) else []
    video = next(
        (
            item
            for item in streams
            if isinstance(item, dict) and item.get("codec_type") == "video"
        ),
        {},
    )
    audio = next(
        (
            item
            for item in streams
            if isinstance(item, dict) and item.get("codec_type") == "audio"
        ),
        {},
    )
    format_data = (
        metadata.get("format") if isinstance(metadata.get("format"), dict) else {}
    )

    def safe_text(value):
        return value[:32] if isinstance(value, str) else None

    def safe_integer(value):
        try:
            number = int(value)
            return number if 0 < number <= 2_000_000_000 else None
        except (TypeError, ValueError, OverflowError):
            return None

    try:
        duration = float(format_data.get("duration"))
        if not math.isfinite(duration) or duration <= 0:
            duration = None
    except (TypeError, ValueError, OverflowError):
        duration = None
    return {
        "width": safe_integer(video.get("width")),
        "height": safe_integer(video.get("height")),
        "video_codec": safe_text(video.get("codec_name")),
        "audio_codec": safe_text(audio.get("codec_name")),
        "bitrate": safe_integer(video.get("bit_rate") or format_data.get("bit_rate")),
        "duration_seconds": duration,
        "quality_source": "original_managed_media",
    }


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


@app.post("/video/transcribe", status_code=202)
def video_transcribe(req: TranscribeRequest):
    media_path = _resolve_input(req.input_path)
    manager = _get_job_manager()
    try:
        reservation = manager.reserve()
    except JobQueueFull as error:
        raise HTTPException(
            429, "Transcription queue is full. Try again later."
        ) from error
    except JobManagerStopped as error:
        raise HTTPException(503, "Transcription job service is unavailable.") from error

    def transcribe_job(control):
        control.set_stage("waiting_for_media")
        with media_resource_limiter.acquire_cancellable(
            control.cancel_event,
            operation="transcription",
        ):
            control.raise_if_cancelled()
            control.set_stage("transcribing")
            result = transcribe_audio(str(media_path), hotwords=req.hotwords)
            control.raise_if_cancelled()
            transcription_result_store.put(control.job_id, result)
        return None

    try:
        return manager.submit_controlled_reserved(
            reservation,
            transcribe_job,
            error_message="Transcription failed.",
            result_metadata={"kind": "transcription"},
            output_required=False,
        )
    except JobQueueFull as error:
        manager.release(reservation)
        raise HTTPException(
            429, "Transcription queue is full. Try again later."
        ) from error
    except JobManagerStopped as error:
        manager.release(reservation)
        raise HTTPException(503, "Transcription job service is unavailable.") from error
    except BaseException:
        manager.release(reservation)
        raise


def _get_transcription_job(job_id: str) -> dict:
    job = _get_job_manager().get(job_id)
    if job is None or job.get("metadata", {}).get("kind") != "transcription":
        raise HTTPException(404, "Transcription job not found.")
    return job


@app.get("/video/transcribe/{job_id}")
def get_transcription_job(job_id: str):
    job = _get_transcription_job(job_id)
    status = "running" if job["status"] == "processing" else job["status"]
    response = {
        "job_id": job_id,
        "status": status,
        "created_at": job["created_at"],
        "started_at": job["started_at"],
        "completed_at": job["completed_at"],
    }
    if job.get("stage") is not None:
        response["stage"] = job["stage"]
    if status == "failed":
        response["error"] = job.get("error", "Transcription failed.")
    return response


@app.get("/video/transcribe/{job_id}/result")
def get_transcription_result(job_id: str):
    job = _get_transcription_job(job_id)
    if job["status"] != "completed":
        raise HTTPException(409, "Transcription result is not ready.")
    result = transcription_result_store.get(job_id)
    if result is None:
        raise HTTPException(
            404, "Transcription result is no longer available in this backend session."
        )
    return result


@app.post("/video/transcribe/{job_id}/cancel")
def cancel_transcription_job(job_id: str):
    _get_transcription_job(job_id)
    result = _get_job_manager().cancel(job_id)
    if result == "not_found":
        raise HTTPException(404, "Transcription job not found.")
    if result == "rejected":
        raise HTTPException(
            409,
            "Transcription cancellation was rejected because the job is no longer active.",
        )
    return {"job_id": job_id, "status": "cancellation_requested"}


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


@app.post("/editing/direct")
def editing_direct(req: EditingDirectorRequest):
    """Analyze one transcript interval and return a validated style decision."""
    try:
        analysis = analyze_clip(
            req.transcription,
            clip_start=req.clip_start,
            clip_end=req.clip_end,
            highlight_metadata=req.highlight_metadata,
            speaker_count=req.speaker_count,
            emotional_tone=req.emotional_tone,
            context_tags=req.context_tags,
        )
    except EditingAnalysisValidationError as error:
        raise HTTPException(422, str(error)) from error
    return select_style(analysis).model_dump(mode="json")


@app.get("/editing/styles", response_model=EditingStylesResponse)
def editing_styles():
    """Expose only the backend-registered style choices and their validated defaults."""
    return {
        "families": [
            {
                "id": family.id,
                "name": family.name,
                "description": family.description,
                "default_variant_id": family.default_variant_id,
                "variants": [
                    {
                        "id": variant.id,
                        "name": variant.name,
                        "description": variant.description,
                        "configuration": configuration_for_variant(
                            variant.id
                        ).model_dump(mode="json"),
                    }
                    for variant in family.variants
                ],
            }
            for family in STYLE_FAMILIES
        ]
    }


@app.post("/editing/plan", response_model=EditingPlanResponse)
def inspect_editing_plan(request: EditingJobRequest):
    """Return current canonical B-roll and sound plans without queuing a render."""
    if request.configuration.aspect_ratio != "9:16":
        raise HTTPException(
            422, "The current editing renderer supports only 9:16 output."
        )
    with media_resource_limiter.try_acquire("editing_plan_validation") as acquired:
        if not acquired:
            _log_media_resource_rejection("editing_plan_validation")
            raise HTTPException(429, MEDIA_BUSY_MESSAGE)
        try:
            validate_source_clip(
                clip_output_store,
                CLIPS_DIR,
                request.input_clip_filename,
                request.source_start_seconds,
                request.duration_seconds,
            )
        except InvalidEditingInput as error:
            raise HTTPException(422, "Invalid input clip.") from error
    try:
        _, _, snapshot = _editing_plan_snapshot(request)
    except (OSError, sqlite3.Error) as error:
        raise HTTPException(503, "Asset library is unavailable.") from error
    return snapshot


def _validate_render_source(
    input_path: str, clip_start: float, clip_end: float
) -> Path:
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
        raise HTTPException(
            422, "Render interval must fit within the video and be at most 90 seconds."
        )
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
        raise HTTPException(
            429, "Render job queue is full. Try again later."
        ) from error
    except JobManagerStopped as error:
        raise HTTPException(503, "Render job service is unavailable.") from error

    try:
        with media_resource_limiter.try_acquire(
            "subtitle_render_validation"
        ) as acquired:
            if not acquired:
                _log_media_resource_rejection("subtitle_render_validation")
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
            with media_resource_limiter.acquire("subtitle_render"):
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
                        on_published=lambda info: (
                            clip_output_store.record_published_identity(
                                output.name, info
                            )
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
        raise HTTPException(
            429, "Render job queue is full. Try again later."
        ) from error
    except JobManagerStopped as error:
        manager.release(reservation)
        raise HTTPException(503, "Render job service is unavailable.") from error
    except BaseException:
        manager.release(reservation)
        raise
