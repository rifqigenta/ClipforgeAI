"""Deterministic, metadata-only B-roll planning with registered graphic fallback."""

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


STOP_WORDS = {"about", "after", "again", "also", "because", "been", "before", "being", "between", "could", "does", "from", "have", "into", "just", "more", "most", "only", "other", "over", "said", "some", "such", "than", "that", "them", "then", "there", "these", "they", "this", "through", "very", "what", "when", "where", "which", "while", "with", "would", "your", "the", "and", "for", "you", "are", "was", "were", "will", "not", "but", "can", "our", "their", "it's", "it's"}


def _terms(text: str) -> set[str]:
    return {word.casefold() for word in re.findall(r"[\w'-]{3,}", text, flags=re.UNICODE) if word.casefold() not in STOP_WORDS}


class BrollPlacement(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    asset_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    asset_file: str | None = Field(default=None, pattern=r"^assets/[0-9a-f]{32}\.[a-z0-9]{1,8}$")
    start: float = Field(ge=0, allow_inf_nan=False)
    duration: float = Field(gt=0, le=5, allow_inf_nan=False)
    rationale: str = Field(max_length=180)
    relevance_basis: tuple[Literal["transcript_token_overlap", "preference_tag_overlap", "style_compatibility"], ...]


class MotionGraphic(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    treatment: Literal["keyword_card", "topic_card", "timeline", "abstract_shapes"]
    start: float = Field(ge=0, allow_inf_nan=False)
    duration: float = Field(gt=0, le=4, allow_inf_nan=False)
    text: str = Field(default="", max_length=72)
    rationale: str = Field(max_length=180)
    content_source: Literal["transcript_excerpt", "registered_abstract"]


class BrollPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    placements: tuple[BrollPlacement, ...] = Field(max_length=2)
    motion_graphics: tuple[MotionGraphic, ...] = Field(max_length=2)
    rationale: str = Field(max_length=240)
    visual_analysis: Literal["not_performed"] = "not_performed"


def create_broll_plan(
    *, text: str, duration: float, style_family_id: str, strategy: str,
    assets: list[dict], preferred_tags: list[str] | None = None,
    avoid_asset_ids: set[str] | None = None,
    segments: list[dict] | None = None,
) -> BrollPlan:
    if strategy == "none":
        return BrollPlan(placements=(), motion_graphics=(), rationale="B-roll is disabled by the selected editing configuration.")
    terms = _terms(text)
    preferences = {tag.casefold() for tag in (preferred_tags or [])}
    avoided = avoid_asset_ids or set()
    windows = [
        {"text": str(item.get("text", "")), "start": float(item.get("start", 0)), "end": float(item.get("end", duration))}
        for item in (segments or [])
        if isinstance(item, dict) and isinstance(item.get("text"), str)
        and isinstance(item.get("start"), (int, float)) and isinstance(item.get("end"), (int, float))
        and 0 <= item["start"] < item["end"] <= duration
    ][:200]
    if not windows:
        windows = [{"text": text, "start": 0.0, "end": duration}]
    ranked = []
    for index, asset in enumerate(assets if strategy != "motion_graphics_only" else []):
        if asset.get("category") != "footage" or not asset.get("approved_for_use") or asset.get("rights_status") in {"unverified", "prohibited"}:
            continue
        if asset.get("asset_id") in avoided or not asset.get("duration_seconds") or asset["duration_seconds"] < min(0.12, duration * 0.12):
            continue
        tags = {tag.casefold() for tag in asset.get("tags", [])}
        metadata_terms = _terms(" ".join([asset.get("description", ""), *asset.get("tags", [])]))
        preference_matches = len(preferences & tags)
        for window_index, window in enumerate(windows):
            transcript_matches = len(_terms(window["text"]) & metadata_terms)
            # Relevant language is metadata overlap only; footage pixels are not analyzed.
            score = transcript_matches * 2 + preference_matches * 4 + (1 if style_family_id in tags else 0)
            if score > 0:
                basis = tuple(name for name, matched in (
                    ("transcript_token_overlap", transcript_matches > 0),
                    ("preference_tag_overlap", preference_matches > 0),
                    ("style_compatibility", style_family_id in tags),
                ) if matched)
                ranked.append((-score, window_index, asset.get("relative_path", ""), index, asset, basis, window))
    ranked.sort(key=lambda item: item[:3])
    selected = []
    seen_assets: set[str] = set()
    seen_windows: set[int] = set()
    for item in ranked:
        asset_id = item[4]["asset_id"]
        window_index = item[1]
        if asset_id in seen_assets or window_index in seen_windows:
            continue
        selected.append(item)
        seen_assets.add(asset_id)
        seen_windows.add(window_index)
        if len(selected) == 2:
            break
    placement_list = []
    for item in selected:
        window = item[6]
        asset_duration = float(item[4]["duration_seconds"])
        span = max(0.0, float(window["end"]) - float(window["start"]))
        slot = min(5.0, duration * 0.18, asset_duration, max(0.25, span))
        start = max(0.0, min(duration - slot, (float(window["start"]) + float(window["end"]) - slot) / 2))
        if any(start < existing.start + existing.duration and existing.start < start + slot for existing in placement_list):
            continue
        placement_list.append(BrollPlacement(
            asset_id=item[4]["asset_id"], start=round(start, 3), duration=round(slot, 3), relevance_basis=item[5],
            rationale="Selected for this transcript interval by approved local metadata overlap; visual contents were not analyzed.",
        ))
    placements = tuple(placement_list)
    graphics: tuple[MotionGraphic, ...] = ()
    if len(placements) < 2 and strategy in {"licensed_local_when_available", "motion_graphics_only"}:
        graphic_duration = min(3.5, duration * 0.16)
        candidates = [duration * 0.55, duration * 0.8, duration * 0.15]
        graphic_start = next((
            max(0.0, min(duration - graphic_duration, candidate))
            for candidate in candidates
            if not any(
                max(0.0, min(duration - graphic_duration, candidate)) < placement.start + placement.duration
                and placement.start < max(0.0, min(duration - graphic_duration, candidate)) + graphic_duration
                for placement in placements
            )
        ), max(0.0, duration - graphic_duration))
        words = sorted(terms, key=lambda word: (-text.casefold().count(word), word))
        if words:
            graphics = (MotionGraphic(
                treatment="keyword_card" if len(placements) == 0 else "topic_card",
                start=round(graphic_start, 3), duration=round(graphic_duration, 3),
                text=" ".join(words[:3]).title(), rationale="Uses words present in supplied transcript text; no external fact is inferred.",
                content_source="transcript_excerpt",
            ),)
        else:
            graphics = (MotionGraphic(
                treatment="abstract_shapes", start=round(graphic_start, 3),
                duration=round(graphic_duration, 3),
                rationale="Registered abstract treatment used because no suitable approved footage or transcript phrase was available.",
                content_source="registered_abstract",
            ),)
    return BrollPlan(
        placements=placements, motion_graphics=graphics,
        rationale=("Selected approved footage and used a registered graphic where needed." if placements
                   else "No suitable approved local footage matched the supplied metadata; using a registered graphic fallback."),
    )

