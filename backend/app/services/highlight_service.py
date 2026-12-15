"""Deterministic, content-agnostic highlight ranking for Whisper transcripts."""

from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
import math
import re
from statistics import median
from typing import Any
import unicodedata


MAX_TRANSCRIPT_SEGMENTS = 10_000
MAX_TRANSCRIPT_TEXT_CHARS = 2_000_000
MAX_SEGMENT_TEXT_CHARS = 4_000
MAX_ANALYSIS_ANCHORS = 1_000
MAX_EXCERPT_CHARS = 1_200
MAX_CLIP_DURATION_SECONDS = 90.0
TOKEN_PATTERN = re.compile(r"\w+", re.UNICODE)
MIN_NOVELTY_SEGMENTS = 5
MIN_NOVELTY_TOKENS = 30
SCORING_ALGORITHM = "local_transcript_signals_v2"

SCORING_WEIGHTS = {
    "expressiveness": 0.20,
    "question_followed_by_utterance": 0.20,
    "lexical_novelty": 0.20,
    "lexical_diversity": 0.15,
    "pace_change": 0.15,
    "segment_density": 0.10,
}

_REASON_TEXT = {
    "expressiveness": "Contains expressive question or exclamation punctuation.",
    "question_followed_by_utterance": "A question is followed by another transcript segment within eight seconds.",
    "lexical_novelty": "Uses words that are uncommon elsewhere in this transcript.",
    "lexical_diversity": "Uses a comparatively varied vocabulary.",
    "pace_change": "Speaking pace differs from the transcript's typical pace.",
    "segment_density": "Has more transcript segments per second than the source-wide rate.",
}


class TranscriptValidationError(ValueError):
    """The transcript envelope or analysis configuration is invalid."""


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


@dataclass(frozen=True)
class HighlightConfig:
    min_duration: float = 10.0
    target_duration: float = 30.0
    max_duration: float = 60.0
    max_candidates: int = 5
    max_overlap_ratio: float = 0.55

    def __post_init__(self) -> None:
        durations = (self.min_duration, self.target_duration, self.max_duration)
        if any(not _is_finite_number(value) for value in durations):
            raise TranscriptValidationError("Clip duration settings must be finite numbers.")
        if not (0 < self.min_duration <= self.target_duration <= self.max_duration):
            raise TranscriptValidationError("Clip duration settings are inconsistent.")
        if self.max_duration > MAX_CLIP_DURATION_SECONDS:
            raise TranscriptValidationError("Maximum clip duration cannot exceed 90 seconds.")
        if (
            isinstance(self.max_candidates, bool)
            or not isinstance(self.max_candidates, int)
            or not 1 <= self.max_candidates <= 20
        ):
            raise TranscriptValidationError("Candidate count must be between 1 and 20.")
        if not _is_finite_number(self.max_overlap_ratio) or not 0 <= self.max_overlap_ratio < 1:
            raise TranscriptValidationError("Overlap ratio must be between zero and one.")


@dataclass
class _Segment:
    start: float
    end: float
    text: str


def analyze_transcript(
    transcript: Mapping[str, Any],
    config: HighlightConfig | None = None,
) -> dict[str, Any]:
    """Return ranked time windows with transparent, transcript-relative signals.

    Segment-level defects are omitted and counted in ``warnings``. Invalid
    transcript envelopes and invalid configuration raise TranscriptValidationError.
    """
    settings = config or HighlightConfig()
    duration, segments, warning_counts = normalize_transcript_segments(transcript)
    warnings: Counter[str] = Counter(warning_counts)
    if not segments:
        warnings["no_valid_segments"] += 1
        warnings["lexical_novelty_unavailable"] += 1
        return _result(duration, [], warnings)

    features, novelty_available = _score_segments(segments)
    if not novelty_available:
        warnings["lexical_novelty_unavailable"] += 1
    windows = _candidate_windows(segments, duration, settings, features)
    ranked = _rank_and_deduplicate(windows, settings)
    candidates = [
        _serialize_candidate(index + 1, window, segments)
        for index, window in enumerate(ranked[: settings.max_candidates])
    ]
    return _result(duration, candidates, warnings)


def _normalize_segments(
    raw_segments: list[Any], duration: float, warnings: Counter[str]
) -> list[_Segment]:
    normalized: list[_Segment] = []
    seen: set[tuple[float, float, str]] = set()

    for raw in raw_segments:
        if not isinstance(raw, Mapping):
            warnings["invalid_segment"] += 1
            continue
        start = raw.get("start")
        end = raw.get("end")
        text = raw.get("text")
        if not _is_finite_number(start) or not _is_finite_number(end) or not isinstance(text, str):
            warnings["invalid_segment"] += 1
            continue
        if len(text) > MAX_SEGMENT_TEXT_CHARS:
            warnings["segment_text_too_long"] += 1
            continue
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            warnings["invalid_segment"] += 1
            continue
        text = " ".join(text.split())
        if not text:
            warnings["empty_segment"] += 1
            continue
        if start < 0 or end <= start or start >= duration:
            warnings["invalid_segment_time"] += 1
            continue
        clipped_end = min(float(end), duration)
        if clipped_end <= start:
            warnings["invalid_segment_time"] += 1
            continue
        if end > duration:
            warnings["segment_clipped_to_duration"] += 1
        segment = _Segment(float(start), clipped_end, text)
        identity = (segment.start, segment.end, segment.text)
        if identity in seen:
            warnings["duplicate_segment"] += 1
            continue
        seen.add(identity)
        normalized.append(segment)

    normalized.sort(key=lambda segment: (segment.start, segment.end, segment.text.casefold()))
    merged: list[_Segment] = []
    for segment in normalized:
        if merged and segment.start < merged[-1].end:
            previous = merged[-1]
            previous.end = max(previous.end, segment.end)
            if segment.text.casefold() != previous.text.casefold():
                previous.text = f"{previous.text} {segment.text}"
            warnings["overlapping_segments_merged"] += 1
        else:
            merged.append(segment)
    return merged


def normalize_transcript_segments(
    transcript: Mapping[str, Any],
) -> tuple[float, list[_Segment], dict[str, int]]:
    """Validate a transcript envelope and return its normalized, valid segments.

    This exposes the same segment normalization used by highlight analysis so
    adjacent deterministic analyzers can consume the existing transcript
    contract without maintaining a second parser.
    """
    if not isinstance(transcript, Mapping):
        raise TranscriptValidationError("Transcript must be an object.")
    duration = transcript.get("duration")
    if not _is_finite_number(duration) or duration <= 0:
        raise TranscriptValidationError("Transcript duration must be a finite positive number.")

    raw_segments = transcript.get("segments")
    if not isinstance(raw_segments, list):
        raise TranscriptValidationError("Transcript segments must be a list.")
    if len(raw_segments) > MAX_TRANSCRIPT_SEGMENTS:
        raise TranscriptValidationError(
            f"Transcript cannot contain more than {MAX_TRANSCRIPT_SEGMENTS} segments."
        )
    total_text_chars = sum(
        len(segment.get("text", ""))
        for segment in raw_segments
        if isinstance(segment, Mapping) and isinstance(segment.get("text", ""), str)
    )
    if total_text_chars > MAX_TRANSCRIPT_TEXT_CHARS:
        raise TranscriptValidationError("Transcript text exceeds the analysis size limit.")

    warnings: Counter[str] = Counter()
    segments = _normalize_segments(raw_segments, float(duration), warnings)
    if not raw_segments:
        warnings["empty_transcript"] += 1
    return float(duration), segments, dict(warnings)


def _is_cjk(char: str) -> bool:
    codepoint = ord(char)
    return (
        0x3400 <= codepoint <= 0x4DBF
        or 0x4E00 <= codepoint <= 0x9FFF
        or 0xF900 <= codepoint <= 0xFAFF
        or 0x20000 <= codepoint <= 0x2FA1F
        or 0x3040 <= codepoint <= 0x30FF
        or 0xAC00 <= codepoint <= 0xD7AF
    )


def _tokens(text: str) -> list[str]:
    """Tokenize words and approximate unspaced CJK text with character bigrams."""
    normalized = unicodedata.normalize("NFKC", text).casefold()
    tokens: list[str] = []
    run = ""
    run_is_cjk: bool | None = None

    def flush() -> None:
        nonlocal run
        if not run:
            return
        if run_is_cjk:
            tokens.extend(run[index:index + 2] for index in range(max(1, len(run) - 1)))
        else:
            tokens.extend(TOKEN_PATTERN.findall(run))
        run = ""

    for char in normalized:
        is_cjk = _is_cjk(char)
        if char.isalnum() or char == "_":
            if run and run_is_cjk != is_cjk:
                flush()
            run_is_cjk = is_cjk
            run += char
        else:
            flush()
            run_is_cjk = None
    flush()
    return tokens


def _score_segments(segments: list[_Segment]) -> tuple[list[dict[str, float]], bool]:
    token_lists = [_tokens(segment.text) for segment in segments]
    token_frequency: Counter[str] = Counter(
        token for segment_tokens in token_lists for token in set(segment_tokens)
    )
    speaking_rates = [
        len(tokens) / max(segment.end - segment.start, 0.25)
        for segment, tokens in zip(segments, token_lists)
        if tokens
    ]
    typical_rate = median(speaking_rates) if speaking_rates else 0.0
    novelty_available = (
        len(segments) >= MIN_NOVELTY_SEGMENTS
        and sum(map(len, token_lists)) >= MIN_NOVELTY_TOKENS
    )

    features: list[dict[str, float]] = []
    for index, (segment, tokens) in enumerate(zip(segments, token_lists)):
        unique_tokens = set(tokens)
        text = segment.text
        normalized_text = unicodedata.normalize("NFKC", text)
        expression = min(1.0, (normalized_text.count("?") + normalized_text.count("!")) / 2.0)
        questions = float("?" in normalized_text or "؟" in normalized_text)
        followed_segment = 0.0
        if questions and index + 1 < len(segments):
            gap = segments[index + 1].start - segment.end
            followed_segment = float(0 <= gap <= 8.0)
        novelty = (
            sum(token_frequency[token] <= 2 for token in unique_tokens) / len(unique_tokens)
            if unique_tokens and novelty_available
            else 0.0
        )
        diversity = len(unique_tokens) / len(tokens) if tokens else 0.0
        rate = len(tokens) / max(segment.end - segment.start, 0.25)
        if typical_rate > 0 and rate > 0:
            pace = min(1.0, abs(math.log((rate + 0.1) / (typical_rate + 0.1))) / math.log(4.0))
        else:
            pace = 0.0
        features.append({
            "expressiveness": expression,
            "question_followed_by_utterance": followed_segment,
            "lexical_novelty": novelty,
            "lexical_diversity": diversity,
            "pace_change": pace,
            "segment_density": 0.0,
            "_question_count": questions,
            "_question_followed": followed_segment,
        })

    for index in range(len(segments)):
        seed_score = sum(
            features[index][name] * weight
            for name, weight in SCORING_WEIGHTS.items()
            if name != "segment_density"
        )
        features[index]["seed_score"] = seed_score
    return features, novelty_available


def _candidate_windows(
    segments: list[_Segment],
    source_duration: float,
    config: HighlightConfig,
    features: list[dict[str, float]],
) -> list[dict[str, Any]]:
    target = min(config.target_duration, source_duration)
    if source_duration <= target:
        candidate_starts = {0.0}
    else:
        candidate_starts: set[float] = set()
        anchor_indices = _select_anchors(features)
        latest_start = source_duration - target
        for index in anchor_indices:
            center = (segments[index].start + segments[index].end) / 2.0
            start = min(max(0.0, center - target / 2.0), latest_start)
            candidate_starts.add(start)

    starts = [segment.start for segment in segments]
    ends = [segment.end for segment in segments]
    feature_names = tuple(SCORING_WEIGHTS)
    prefix_names = (*feature_names, "_question_count", "_question_followed")
    prefixes: dict[str, list[float]] = {name: [0.0] for name in prefix_names}
    for item in features:
        for name in prefix_names:
            prefixes[name].append(prefixes[name][-1] + item[name])

    global_density = len(segments) / source_duration
    windows = []
    for start in sorted(candidate_starts):
        end = min(source_duration, start + target)
        first = bisect_right(ends, start)
        last = bisect_left(starts, end)
        if first >= last:
            continue
        count = last - first
        components = {
            name: (prefixes[name][last] - prefixes[name][first]) / count
            for name in feature_names
        }
        question_count = prefixes["_question_count"][last] - prefixes["_question_count"][first]
        answered_count = prefixes["_question_followed"][last] - prefixes["_question_followed"][first]
        if last > first and features[last - 1]["_question_followed"]:
            # Its response is the next segment, which is outside this window.
            answered_count -= features[last - 1]["_question_followed"]
        components["question_followed_by_utterance"] = (
            answered_count / question_count if question_count else 0.0
        )
        local_density = count / max(end - start, 0.001)
        components["segment_density"] = min(
            1.0, max(0.0, local_density / max(global_density, 0.001) - 1.0) / 3.0
        )
        score = sum(
            round(components[name], 4) * weight
            for name, weight in SCORING_WEIGHTS.items()
        )
        windows.append({
            "start": start,
            "end": end,
            "score": score,
            "components": components,
            "first_segment": first,
            "last_segment": last,
        })
    return windows


def _select_anchors(features: list[dict[str, float]]) -> list[int]:
    count = len(features)
    if count <= MAX_ANALYSIS_ANCHORS:
        return list(range(count))
    half = MAX_ANALYSIS_ANCHORS // 2
    strongest = sorted(
        range(count), key=lambda index: (-features[index]["seed_score"], index)
    )[:half]
    spread = {
        round(index * (count - 1) / (MAX_ANALYSIS_ANCHORS - half - 1))
        for index in range(MAX_ANALYSIS_ANCHORS - half)
    }
    return sorted(set(strongest).union(spread))


def _rank_and_deduplicate(
    windows: list[dict[str, Any]], config: HighlightConfig
) -> list[dict[str, Any]]:
    ordered = sorted(
        windows,
        key=lambda item: (-item["score"], item["start"], item["end"]),
    )
    selected: list[dict[str, Any]] = []
    for window in ordered:
        duration = window["end"] - window["start"]
        duplicate = False
        for existing in selected:
            intersection = max(
                0.0,
                min(window["end"], existing["end"])
                - max(window["start"], existing["start"]),
            )
            shorter = min(duration, existing["end"] - existing["start"])
            if shorter > 0 and intersection / shorter > config.max_overlap_ratio:
                duplicate = True
                break
        if not duplicate:
            selected.append(window)
            if len(selected) >= config.max_candidates:
                break
    return selected


def _serialize_candidate(
    rank: int,
    window: dict[str, Any],
    segments: list[_Segment],
) -> dict[str, Any]:
    first = window["first_segment"]
    last = window["last_segment"]
    excerpt = " ".join(segment.text for segment in segments[first:last]).strip()
    if len(excerpt) > MAX_EXCERPT_CHARS:
        excerpt = excerpt[: MAX_EXCERPT_CHARS - 3].rstrip() + "..."
    components = {
        name: round(value, 4) for name, value in window["components"].items()
    }
    reasons = [
        _REASON_TEXT[name]
        for name, value in components.items()
        if value >= 0.35
    ]
    if not reasons:
        reasons.append("Ranks highest among available transcript windows by combined signals.")
    start = float(window["start"])
    end = float(window["end"])
    return {
        "id": f"candidate-{rank:03d}",
        "rank": rank,
        "start": start,
        "end": end,
        "duration": end - start,
        "score": round(window["score"] * 100.0, 2),
        "score_components": components,
        "reasons": reasons,
        "transcript_excerpt": excerpt,
    }


def _result(duration: float, candidates: list[dict[str, Any]], warnings: Counter[str]) -> dict[str, Any]:
    return {
        "analysis": SCORING_ALGORITHM,
        "scoring": {
            "algorithm": SCORING_ALGORITHM,
            "weights": dict(SCORING_WEIGHTS),
            "formula": "round(sum(rounded_component * weight) * 100, 2)",
            "score_scale": 100,
            "component_rounding_decimals": 4,
            "score_rounding_decimals": 2,
            "unavailable_components": (
                ["lexical_novelty"]
                if warnings.get("lexical_novelty_unavailable")
                else []
            ),
        },
        "source_duration": duration,
        "candidate_count": len(candidates),
        "warnings": [
            {"code": code, "count": count}
            for code, count in sorted(warnings.items())
        ],
        "candidates": candidates,
    }
