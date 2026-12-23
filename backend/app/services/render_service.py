"""Subtitle-aware vertical rendering built on the existing atomic clip service."""

from pathlib import Path
import tempfile
from typing import Callable
import os

from app.services.subtitle_service import (
    SubtitleDocument,
    SubtitleTemplateSettings,
    prepare_subtitles,
    render_ass,
)
from app.services.video_service import MAX_RENDER_OUTPUT_BYTES, create_clip


VERTICAL_WIDTH = 720
VERTICAL_HEIGHT = 1280


def render_vertical_clip(
    input_path: str,
    output_path: str,
    clip_start: float,
    clip_end: float,
    transcript: dict,
    *,
    template_id: str = "clean",
    settings: SubtitleTemplateSettings | None = None,
    on_published: Callable[[os.stat_result], None] | None = None,
) -> SubtitleDocument:
    """Render a clipped 9:16 video with burned-in transcript subtitles.

    FFmpeg applies an aspect-preserving center crop before the subtitle filter.
    The output is atomically published by ``video_service.create_clip``.
    """
    document = prepare_subtitles(
        transcript,
        clip_start=clip_start,
        clip_end=clip_end,
    )
    render_prepared_vertical_clip(
        input_path,
        output_path,
        clip_start,
        clip_end,
        document,
        template_id=template_id,
        settings=settings,
        on_published=on_published,
    )
    return document


def render_prepared_vertical_clip(
    input_path: str,
    output_path: str,
    clip_start: float,
    clip_end: float,
    document: SubtitleDocument,
    *,
    template_id: str = "clean",
    settings: SubtitleTemplateSettings | None = None,
    on_published: Callable[[os.stat_result], None] | None = None,
) -> None:
    """Render an already validated, clip-specific subtitle document."""
    ass_script = render_ass(document, template_id, settings)
    with tempfile.TemporaryDirectory(prefix="clipforge-subtitles-") as temporary:
        subtitle_file = Path(temporary) / "captions.ass"
        subtitle_file.write_text(ass_script, encoding="utf-8")
        create_clip(
            input_path,
            output_path,
            clip_start,
            clip_end - clip_start,
            vertical=True,
            on_published=on_published,
            subtitle_path=str(subtitle_file),
            max_output_bytes=MAX_RENDER_OUTPUT_BYTES,
            preset=os.getenv("CLIPFORGE_RENDER_PRESET", "veryfast"),
            audio_filter="loudnorm=I=-14:TP=-1.5:LRA=11",
        )
