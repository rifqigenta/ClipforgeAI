"""Normalize existing transcript and highlight data for style selection."""

from collections.abc import Mapping
from typing import Generic, Literal, TypeVar
import math
import re
import unicodedata

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from app.services.highlight_service import TranscriptValidationError, normalize_transcript_segments


SignalState = Literal["known", "heuristic", "unavailable"]
Tone = Literal["calm", "excited", "serious", "sad", "angry", "warm", "humorous"]
T = TypeVar("T")
WORD_PATTERN = re.compile(r"[^\W_]+(?:['’][^\W_]+)*", re.UNICODE)
FIRST_PERSON_WORDS = {
    "i", "me", "my", "mine", "we", "us", "our", "ours", "myself", "ourselves",
    "saya", "aku", "kami", "kita", "ku", "gue", "gua",
}
EXPLANATORY_WORDS = {
    "because", "means", "mean", "example", "explain", "explained", "therefore",
    "sebab", "karena", "artinya", "contoh", "yaitu", "adalah", "cara", "langkah",
}
MAX_CONTEXT_TAGS = 16
MAX_CONTEXT_TAG_CHARS = 64
MAX_HIGHLIGHT_REASONS = 12
MAX_HIGHLIGHT_REASON_CHARS = 240


class AnalysisModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AnalysisSignal(AnalysisModel, Generic[T]):
    state: SignalState
    value: T | None = None
    note: str

    @model_validator(mode="after")
    def require_value_for_available_signals(self):
        if self.state == "unavailable" and self.value is not None:
            raise ValueError("Unavailable signals cannot contain a value.")
        if self.state != "unavailable" and self.value is None:
            raise ValueError("Available signals must contain a value.")
        return self


class HighlightMetadata(AnalysisModel):
    id: str | None = Field(default=None, max_length=80)
    rank: int | None = Field(default=None, ge=1, strict=True)
    score: float = Field(strict=True, ge=0.0, le=100.0, allow_inf_nan=False)
    score_components: dict[str, float] = Field(default_factory=dict, max_length=16)
    reasons: tuple[str, ...] = Field(default_factory=tuple, max_length=12)
    algorithm: str | None = Field(default=None, max_length=80)
    start: float | None = Field(default=None, strict=True, ge=0.0, allow_inf_nan=False)
    end: float | None = Field(default=None, strict=True, gt=0.0, allow_inf_nan=False)
    duration: float | None = Field(default=None, strict=True, gt=0.0, le=90.0, allow_inf_nan=False)
    transcript_excerpt: str | None = Field(default=None, max_length=1_200)

    @model_validator(mode="before")
    @classmethod
    def reject_coerced_component_values(cls, value):
        if isinstance(value, Mapping):
            components = value.get("score_components", {})
            if isinstance(components, Mapping) and any(
                isinstance(score, bool) or not isinstance(score, (int, float))
                for score in components.values()
            ):
                raise ValueError("Highlight components must be numeric.")
        return value

    @model_validator(mode="after")
    def validate_component_scores(self):
        if any(isinstance(value, bool) or not math.isfinite(value) or not 0 <= value <= 1 for value in self.score_components.values()):
            raise ValueError("Highlight components must be finite values from zero to one.")
        if any(not isinstance(reason, str) or len(reason) > MAX_HIGHLIGHT_REASON_CHARS for reason in self.reasons):
            raise ValueError("Highlight reason is invalid or too long.")
        return self


class ClipAnalysis(AnalysisModel):
    schema_version: Literal[1] = 1
    source_duration_seconds: float = Field(strict=True, gt=0, allow_inf_nan=False)
    clip_start_seconds: float = Field(strict=True, ge=0, allow_inf_nan=False)
    clip_end_seconds: float = Field(strict=True, gt=0, allow_inf_nan=False)
    clip_duration_seconds: float = Field(strict=True, gt=0, le=90, allow_inf_nan=False)
    transcript_available: StrictBool
    valid_segment_count: int = Field(ge=0, le=10_000)
    speaking_rate_wpm: AnalysisSignal[float]
    highlight_score: AnalysisSignal[float]
    question_density: AnalysisSignal[float]
    first_person_story_signal: AnalysisSignal[float]
    explanatory_language_signal: AnalysisSignal[float]
    expressive_punctuation_signal: AnalysisSignal[float]
    speaker_count: AnalysisSignal[int]
    emotional_tone: AnalysisSignal[Tone]
    context_tags: AnalysisSignal[list[str]]
    highlight_metadata: HighlightMetadata | None = None
    highlight_reasons: tuple[str, ...] = Field(default_factory=tuple)
    normalization_warnings: tuple[str, ...] = Field(default_factory=tuple)

    @model_validator(mode="before")
    @classmethod
    def reject_coerced_signal_values(cls, value):
        if not isinstance(value, Mapping):
            return value
        float_signals = (
            "speaking_rate_wpm", "highlight_score", "question_density", "first_person_story_signal",
            "explanatory_language_signal", "expressive_punctuation_signal",
        )
        for name in float_signals:
            signal = value.get(name)
            raw = signal.get("value") if isinstance(signal, Mapping) else None
            if raw is not None and (isinstance(raw, bool) or not isinstance(raw, (int, float))):
                raise ValueError(f"{name} must contain a numeric value.")
        speaker = value.get("speaker_count")
        raw_speaker = speaker.get("value") if isinstance(speaker, Mapping) else None
        if raw_speaker is not None and (isinstance(raw_speaker, bool) or not isinstance(raw_speaker, int)):
            raise ValueError("speaker_count must contain an integer value.")
        return value

    @model_validator(mode="after")
    def validate_clip_interval(self):
        if self.clip_end_seconds <= self.clip_start_seconds:
            raise ValueError("Clip end must be after clip start.")
        if self.clip_end_seconds > self.source_duration_seconds:
            raise ValueError("Clip interval must fit within the source duration.")
        if abs(self.clip_duration_seconds - (self.clip_end_seconds - self.clip_start_seconds)) > 1e-6:
            raise ValueError("Clip duration must match its interval.")
        if not self.transcript_available and self.valid_segment_count:
            raise ValueError("A missing transcript cannot contain valid segments.")
        if self.transcript_available and not self.valid_segment_count:
            raise ValueError("A transcript marked available must contain a valid segment.")
        for field_name in (
            "speaking_rate_wpm", "highlight_score", "question_density", "first_person_story_signal",
            "explanatory_language_signal", "expressive_punctuation_signal",
        ):
            signal = getattr(self, field_name)
            if signal.value is not None and not math.isfinite(signal.value):
                raise ValueError(f"{field_name} must be finite.")
        if self.speaking_rate_wpm.value is not None and not 0 <= self.speaking_rate_wpm.value <= 1000:
            raise ValueError("Speaking rate must be from zero to 1000 words per minute.")
        if self.highlight_score.value is not None and not 0 <= self.highlight_score.value <= 100:
            raise ValueError("Highlight score must be from zero to 100.")
        for field_name in (
            "question_density", "first_person_story_signal", "explanatory_language_signal",
            "expressive_punctuation_signal",
        ):
            signal_value = getattr(self, field_name).value
            if signal_value is not None and not 0 <= signal_value <= 1:
                raise ValueError(f"{field_name} must be from zero to one.")
        if self.speaker_count.value is not None and not 1 <= self.speaker_count.value <= 20:
            raise ValueError("Speaker count must be from one to 20.")
        if self.emotional_tone.value is not None and self.emotional_tone.value not in Tone.__args__:
            raise ValueError("Unsupported emotional tone value.")
        if self.context_tags.value is not None and (
            len(self.context_tags.value) > MAX_CONTEXT_TAGS
            or any(not tag or len(tag) > MAX_CONTEXT_TAG_CHARS for tag in self.context_tags.value)
        ):
            raise ValueError("Context tags exceed their limits.")
        return self


def _signal(state: SignalState, value, note: str):
    return AnalysisSignal(state=state, value=value, note=note)


def _unavailable(note: str):
    return _signal("unavailable", None, note)


def _segment_words(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return WORD_PATTERN.findall(normalized)


def analyze_clip(
    transcription: Mapping,
    *,
    clip_start: float = 0.0,
    clip_end: float | None = None,
    highlight_score: float | None = None,
    highlight_reasons: list[str] | tuple[str, ...] | None = None,
    highlight_metadata: Mapping | None = None,
    speaker_count: int | None = None,
    emotional_tone: Tone | None = None,
    context_tags: list[str] | tuple[str, ...] | None = None,
) -> ClipAnalysis:
    """Build deterministic analysis, reusing the highlight transcript normalizer.

    Text-derived values are transparent lexical heuristics. Emotion and speaker
    values remain unavailable unless an upstream caller explicitly supplies them.
    """
    source_duration, segments, warnings = normalize_transcript_segments(transcription)
    if isinstance(clip_start, bool) or not isinstance(clip_start, (int, float)):
        raise TranscriptValidationError("Clip start must be a finite number.")
    if isinstance(clip_end, bool) or (clip_end is not None and not isinstance(clip_end, (int, float))):
        raise TranscriptValidationError("Clip end must be a finite number.")
    start = float(clip_start)
    end = source_duration if clip_end is None else float(clip_end)
    if not math.isfinite(start) or not math.isfinite(end):
        raise TranscriptValidationError("Clip interval values must be finite.")
    if start < 0 or end <= start or end > source_duration or end - start > 90:
        raise TranscriptValidationError("Clip interval must fit within the source and be at most 90 seconds.")

    normalized_highlight = None
    if highlight_metadata is not None:
        try:
            normalized_highlight = HighlightMetadata.model_validate(highlight_metadata)
        except (ValueError, TypeError) as error:
            raise TranscriptValidationError("Highlight metadata is malformed.") from error
        if highlight_score is not None:
            if isinstance(highlight_score, bool) or not isinstance(highlight_score, (int, float)):
                raise TranscriptValidationError("Highlight score must be a finite number from zero to 100.")
            if not math.isfinite(float(highlight_score)) or float(highlight_score) != normalized_highlight.score:
                raise TranscriptValidationError("Highlight score conflicts with its metadata.")
        highlight_score = normalized_highlight.score
        if highlight_reasons is None:
            highlight_reasons = normalized_highlight.reasons
        if normalized_highlight.start is not None and abs(normalized_highlight.start - start) > 0.01:
            raise TranscriptValidationError("Highlight metadata start does not match the clip interval.")
        if normalized_highlight.end is not None and abs(normalized_highlight.end - end) > 0.01:
            raise TranscriptValidationError("Highlight metadata end does not match the clip interval.")
        if normalized_highlight.duration is not None and abs(normalized_highlight.duration - (end - start)) > 0.01:
            raise TranscriptValidationError("Highlight metadata duration does not match the clip interval.")
    if highlight_score is not None:
        if isinstance(highlight_score, bool) or not isinstance(highlight_score, (int, float)):
            raise TranscriptValidationError("Highlight score must be a finite number from zero to 100.")
        if not math.isfinite(float(highlight_score)) or not 0 <= float(highlight_score) <= 100:
            raise TranscriptValidationError("Highlight score must be a finite number from zero to 100.")
    if speaker_count is not None and (
        isinstance(speaker_count, bool) or not isinstance(speaker_count, int) or not 1 <= speaker_count <= 20
    ):
        raise TranscriptValidationError("Speaker count must be an integer from one to 20.")
    if emotional_tone is not None and emotional_tone not in Tone.__args__:
        raise TranscriptValidationError("Unsupported emotional tone value.")
    if highlight_reasons is None:
        reasons: list[str] = []
    elif isinstance(highlight_reasons, (list, tuple)) and len(highlight_reasons) <= MAX_HIGHLIGHT_REASONS and all(
        isinstance(reason, str) and len(reason) <= MAX_HIGHLIGHT_REASON_CHARS for reason in highlight_reasons
    ):
        reasons = [" ".join(reason.split()) for reason in highlight_reasons]
    else:
        raise TranscriptValidationError("Highlight reasons are malformed or exceed their limits.")
    if context_tags is None:
        tags: list[str] | None = None
    elif isinstance(context_tags, (list, tuple)) and len(context_tags) <= MAX_CONTEXT_TAGS and all(
        isinstance(tag, str) and 0 < len(tag.strip()) <= MAX_CONTEXT_TAG_CHARS for tag in context_tags
    ):
        tags = sorted({" ".join(tag.split()).casefold() for tag in context_tags})
    else:
        raise TranscriptValidationError("Context tags are malformed or exceed their limits.")

    relevant_segments = []
    for segment in segments:
        visible_start = max(segment.start, start)
        visible_end = min(segment.end, end)
        if visible_end > visible_start:
            overlap = visible_end - visible_start
            duration = segment.end - segment.start
            word_count = len(_segment_words(segment.text))
            proportional_word_count = word_count * min(1.0, overlap / duration)
            relevant_segments.append((visible_start, visible_end, segment.text, proportional_word_count))

    word_count = sum(item[3] for item in relevant_segments)
    spoken_seconds = sum(segment_end - segment_start for segment_start, segment_end, _, _ in relevant_segments)
    if word_count and spoken_seconds > 0:
        pace = word_count / spoken_seconds * 60.0
        pace_signal = _signal("heuristic", round(pace, 2), "Transcript word count divided by normalized speech-segment time; partial boundary segments are proportionally estimated.")
    else:
        pace_signal = _unavailable("No usable transcript words and speech timing overlap this clip.")

    if relevant_segments:
        texts = [text for _, _, text, _ in relevant_segments]
        normalized_texts = [unicodedata.normalize("NFKC", text).casefold() for text in texts]
        question_density = sum("?" in text or "？" in text for text in normalized_texts) / len(texts)
        first_person = sum(bool(FIRST_PERSON_WORDS.intersection(_segment_words(text))) for text in texts) / len(texts)
        explanatory = sum(bool(EXPLANATORY_WORDS.intersection(_segment_words(text))) for text in texts) / len(texts)
        expressive = sum(min(1.0, (text.count("?") + text.count("!") + text.count("？") + text.count("！")) / 2.0) for text in normalized_texts) / len(texts)
        question_signal = _signal("heuristic", round(question_density, 4), "Share of normalized segments containing question punctuation; not a dialogue classifier.")
        story_signal = _signal("heuristic", round(first_person, 4), "Share of segments containing first-person pronouns; a lexical storytelling cue only.")
        explain_signal = _signal("heuristic", round(explanatory, 4), "Share of segments containing a small explanatory-word list; not semantic topic analysis.")
        expressive_signal = _signal("heuristic", round(expressive, 4), "Punctuation-based expressiveness cue; it does not detect emotion.")
    else:
        question_signal = _unavailable("No valid transcript segment overlaps this clip.")
        story_signal = _unavailable("No valid transcript segment overlaps this clip.")
        explain_signal = _unavailable("No valid transcript segment overlaps this clip.")
        expressive_signal = _unavailable("No valid transcript segment overlaps this clip.")

    if highlight_score is None:
        highlight_signal = _unavailable("No highlight score was supplied.")
    else:
        highlight_signal = _signal("heuristic", float(highlight_score), "Score supplied by the existing deterministic highlight ranker.")
    speaker_signal = (
        _signal("known", speaker_count, "Explicit speaker count supplied by the caller.")
        if speaker_count is not None else _unavailable("The current transcription schema does not identify speakers.")
    )
    emotion_signal = (
        _signal("known", emotional_tone, "Explicit tone annotation supplied by the caller; ClipForge has no built-in emotion analyzer.")
        if emotional_tone is not None else _unavailable("No implemented emotion analyzer or explicit tone annotation is available.")
    )
    tags_signal = (
        _signal("known", tags, "Context tags explicitly supplied by the caller.")
        if tags is not None else _unavailable("No explicit clip-context tags were supplied.")
    )
    return ClipAnalysis(
        source_duration_seconds=source_duration,
        clip_start_seconds=start,
        clip_end_seconds=end,
        clip_duration_seconds=end - start,
        transcript_available=bool(relevant_segments),
        valid_segment_count=len(relevant_segments),
        speaking_rate_wpm=pace_signal,
        highlight_score=highlight_signal,
        question_density=question_signal,
        first_person_story_signal=story_signal,
        explanatory_language_signal=explain_signal,
        expressive_punctuation_signal=expressive_signal,
        speaker_count=speaker_signal,
        emotional_tone=emotion_signal,
        context_tags=tags_signal,
        highlight_metadata=normalized_highlight,
        highlight_reasons=tuple(reasons),
        normalization_warnings=tuple(sorted(warnings)),
    )
