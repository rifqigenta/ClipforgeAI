"""Deterministic, inspectable per-clip editing-style selection."""

from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.services.clip_analysis_service import ClipAnalysis
from app.services.editing_configuration import EditingConfiguration, configuration_for_variant
from app.services.style_registry import STYLE_FAMILIES, StyleFamily, StyleVariant


FAMILY_PROFILES: dict[str, tuple[tuple[str, float], ...]] = {
    "kinetic_podcast": (
        ("fast_pace", 0.20), ("question_density", 0.14), ("highlight_strength", 0.16),
        ("expressive", 0.13), ("short_clip", 0.08), ("multi_speaker", 0.11),
        ("highlight_pace_change", 0.05), ("highlight_expressiveness", 0.04),
        ("highlight_question_followed_by_utterance", 0.03),
        ("tone_excited", 0.04), ("tone_humorous", 0.01),
    ),
    "cinematic_storytelling": (
        ("first_person", 0.30), ("long_clip", 0.22), ("highlight_strength", 0.08),
        ("expressive", 0.06), ("calm_pace", 0.14), ("context_story", 0.17),
        ("tone_sad", 0.02), ("tone_serious", 0.01),
    ),
    "modern_explainer": (
        ("informative", 0.34), ("question_density", 0.13), ("highlight_strength", 0.10),
        ("calm_pace", 0.12), ("context_education", 0.19), ("long_clip", 0.10),
        ("tone_serious", 0.02),
    ),
    "minimal_editorial": (
        ("low_signal", 0.35), ("calm_pace", 0.24), ("long_clip", 0.16),
        ("short_clip", 0.12), ("informative", 0.13),
    ),
    "dynamic_social": (
        ("short_clip", 0.18), ("fast_pace", 0.18), ("highlight_strength", 0.17),
        ("expressive", 0.16), ("question_density", 0.12), ("multi_speaker", 0.04),
        ("highlight_pace_change", 0.05), ("highlight_expressiveness", 0.04),
        ("highlight_question_followed_by_utterance", 0.03),
        ("tone_excited", 0.03), ("tone_humorous", 0.01),
    ),
    "premium_luxury": (
        ("calm_pace", 0.28), ("long_clip", 0.19), ("first_person", 0.12),
        ("context_luxury", 0.13), ("tone_warm", 0.13), ("low_expressiveness", 0.15),
    ),
}

FAMILY_PRIORS = {
    "kinetic_podcast": 0.18,
    "cinematic_storytelling": 0.18,
    "modern_explainer": 0.18,
    "minimal_editorial": 0.30,
    "dynamic_social": 0.18,
    "premium_luxury": 0.18,
}
FEATURE_LABELS = {
    "fast_pace": "speaking pace is brisk",
    "question_density": "the transcript contains frequent question cues",
    "highlight_strength": "the supplied highlight score is strong",
    "expressive": "punctuation indicates expressive delivery",
    "short_clip": "the clip is short",
    "multi_speaker": "the supplied speaker count indicates multiple speakers",
    "first_person": "first-person language appears in the transcript",
    "long_clip": "the clip has room for a more measured treatment",
    "calm_pace": "the measured speaking pace is relatively calm",
    "context_story": "the supplied context tags indicate storytelling",
    "informative": "explanatory terms appear in the transcript",
    "context_education": "the supplied context tags indicate explanatory material",
    "low_signal": "few content-selection signals are available",
    "context_luxury": "the supplied context tags request a premium treatment",
    "tone_warm": "an explicit warm-tone annotation was supplied",
    "low_expressiveness": "the punctuation cue is restrained",
    "single_speaker": "the supplied speaker count indicates one speaker",
    "high_highlight": "the supplied highlight score is high",
    "tone_excited": "an explicit excited-tone annotation was supplied",
    "tone_humorous": "an explicit humorous-tone annotation was supplied",
    "tone_serious": "an explicit serious-tone annotation was supplied",
    "tone_sad": "an explicit sad-tone annotation was supplied",
    "highlight_pace_change": "highlight metadata indicates a pace change",
    "highlight_expressiveness": "highlight metadata indicates expressive punctuation",
    "highlight_question_followed_by_utterance": "highlight metadata indicates a question followed by another segment",
}


class DecisionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class StyleSelection(DecisionModel):
    family_id: str
    variant_id: str
    confidence: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    method: str
    reasons: tuple[str, ...] = Field(min_length=1, max_length=4)
    used_signals: tuple[str, ...]
    unavailable_signals: tuple[str, ...]
    confidence_meaning: str = (
        "Rule-score separation among registered options; not a probability of semantic correctness."
    )


class EditingDecision(DecisionModel):
    decision_schema_version: Literal[1] = 1
    selection: StyleSelection
    configuration: EditingConfiguration
    analysis: ClipAnalysis | None


def _available(signal) -> float | None:
    return float(signal.value) if signal.state != "unavailable" and signal.value is not None else None


def _features(analysis: ClipAnalysis) -> dict[str, float | None]:
    pace = _available(analysis.speaking_rate_wpm)
    question = _available(analysis.question_density)
    highlight = _available(analysis.highlight_score)
    story = _available(analysis.first_person_story_signal)
    informative = _available(analysis.explanatory_language_signal)
    expressive = _available(analysis.expressive_punctuation_signal)
    speaker_count = _available(analysis.speaker_count)
    emotion = analysis.emotional_tone.value if analysis.emotional_tone.state != "unavailable" else None
    components = analysis.highlight_metadata.score_components if analysis.highlight_metadata else {}
    tags = set(analysis.context_tags.value or []) if analysis.context_tags.state != "unavailable" else None
    contextual = {"storytelling", "story", "narrative", "personal-story"}
    educational = {"education", "explainer", "educational", "how-to", "tutorial"}
    luxury = {"premium", "luxury", "product-story"}

    content_signals = [pace, question, highlight, story, informative, expressive]
    known_count = sum(value is not None for value in content_signals)
    known_count += sum(name in components for name in (
        "pace_change", "expressiveness", "question_followed_by_utterance"
    ))
    if speaker_count is not None:
        known_count += 1
    if tags is not None:
        known_count += 1
    if emotion is not None:
        known_count += 1

    return {
        "fast_pace": min(1.0, max(0.0, (pace - 105.0) / 115.0)) if pace is not None else None,
        "calm_pace": min(1.0, max(0.0, 1.0 - (pace - 70.0) / 170.0)) if pace is not None else None,
        "question_density": question,
        "highlight_strength": highlight / 100.0 if highlight is not None else None,
        "first_person": story,
        "informative": informative,
        "expressive": expressive,
        "low_expressiveness": 1.0 - expressive if expressive is not None else None,
        "short_clip": min(1.0, max(0.0, (45.0 - analysis.clip_duration_seconds) / 40.0)),
        "long_clip": min(1.0, analysis.clip_duration_seconds / 60.0),
        "multi_speaker": min(1.0, max(0.0, (speaker_count - 1.0) / 3.0)) if speaker_count is not None else None,
        "single_speaker": float(speaker_count == 1) if speaker_count is not None else None,
        "tone_warm": float(emotion == "warm") if emotion is not None else None,
        "tone_excited": float(emotion == "excited") if emotion is not None else None,
        "tone_humorous": float(emotion == "humorous") if emotion is not None else None,
        "tone_serious": float(emotion == "serious") if emotion is not None else None,
        "tone_sad": float(emotion == "sad") if emotion is not None else None,
        "highlight_pace_change": components.get("pace_change"),
        "highlight_expressiveness": components.get("expressiveness"),
        "highlight_question_followed_by_utterance": components.get("question_followed_by_utterance"),
        "context_story": float(bool(tags & contextual)) if tags is not None else None,
        "context_education": float(bool(tags & educational)) if tags is not None else None,
        "context_luxury": float(bool(tags & luxury)) if tags is not None else None,
        "low_signal": max(0.0, 1.0 - known_count / 8.0),
        "high_highlight": min(1.0, max(0.0, (highlight - 55.0) / 45.0)) if highlight is not None else None,
        "highlight_pace_change": components.get("pace_change"),
        "highlight_expressiveness": components.get("expressiveness"),
        "highlight_question_followed_by_utterance": components.get("question_followed_by_utterance"),
    }


def _family_score(family: StyleFamily, features: dict[str, float | None]) -> tuple[float, list[tuple[str, float]]]:
    weighted = [
        (name, weight, features.get(name))
        for name, weight in FAMILY_PROFILES[family.id]
        if features.get(name) is not None
    ]
    if not weighted:
        return FAMILY_PRIORS[family.id], []
    weight_total = sum(weight for _, weight, _ in weighted)
    mean_fit = sum(weight * float(value) for _, weight, value in weighted) / weight_total
    coverage = weight_total / sum(weight for _, weight in FAMILY_PROFILES[family.id])
    score = FAMILY_PRIORS[family.id] + 0.68 * mean_fit + 0.10 * coverage
    if family.id == "kinetic_podcast" and (
        (features.get("multi_speaker") or 0.0) >= 0.3 and (features.get("question_density") or 0.0) >= 0.35
    ):
        score += 0.16
    if family.id == "dynamic_social" and (
        (features.get("short_clip") or 0.0) >= 0.6
        and (features.get("highlight_strength") or 0.0) >= 0.7
        and (features.get("expressive") or 0.0) >= 0.5
    ):
        score += 0.16
    if family.id == "cinematic_storytelling" and (
        (features.get("first_person") or 0.0) >= 0.5 and (features.get("long_clip") or 0.0) >= 0.5
    ):
        score += 0.08
    if family.id == "modern_explainer" and (
        (features.get("informative") or 0.0) >= 0.3 and features.get("context_education") == 1.0
    ):
        score += 0.08
    if family.id == "premium_luxury" and features.get("context_luxury") != 1.0 and features.get("tone_warm") != 1.0:
        # A premium brand treatment requires an explicit caller annotation; calm speech alone is insufficient.
        score = FAMILY_PRIORS[family.id] + 0.30 * (score - FAMILY_PRIORS[family.id])
    contributions = sorted(
        ((name, weight * float(value)) for name, weight, value in weighted),
        key=lambda item: (-item[1], item[0]),
    )
    return score, contributions


def _characteristic_fit(characteristic: str, features: dict[str, float | None]) -> float | None:
    feature_name = {
        "fast_pace": "fast_pace",
        "question_rich": "question_density",
        "high_highlight": "high_highlight",
        "expressive": "expressive",
        "short_clip": "short_clip",
        "multi_speaker": "multi_speaker",
        "first_person": "first_person",
        "long_clip": "long_clip",
        "calm_pace": "calm_pace",
        "informative": "informative",
        "low_signal": "low_signal",
    }.get(characteristic)
    return features.get(feature_name) if feature_name else None


def _variant_score(variant: StyleVariant, features: dict[str, float | None]) -> float:
    matches = [
        value for characteristic in variant.selection_characteristics
        if (value := _characteristic_fit(characteristic, features)) is not None
    ]
    return sum(matches) / len(matches) if matches else 0.0


def _fallback(analysis: ClipAnalysis | None, reason: str) -> EditingDecision:
    family_id = "minimal_editorial"
    variant_id = "editorial_classic"
    selection = StyleSelection(
        family_id=family_id,
        variant_id=variant_id,
        confidence=0.25,
        method="safe_fallback_v1",
        reasons=(reason,),
        used_signals=(),
        unavailable_signals=(
            "speaking_rate_wpm", "highlight_score", "question_density", "first_person_story_signal",
            "explanatory_language_signal", "expressive_punctuation_signal", "speaker_count",
            "emotional_tone", "context_tags", "highlight_metadata",
        ),
    )
    return EditingDecision(
        selection=selection,
        configuration=configuration_for_variant(variant_id),
        analysis=analysis,
    )


def select_style(analysis: ClipAnalysis | Mapping) -> EditingDecision:
    """Select one registered style per clip with stable rule-based tie-breaking."""
    try:
        normalized = analysis if isinstance(analysis, ClipAnalysis) else ClipAnalysis.model_validate(analysis)
    except (ValidationError, TypeError, ValueError):
        return _fallback(None, "Clip analysis was invalid; selected the conservative Minimal Editorial default.")

    meaningful = (
        normalized.transcript_available
        or normalized.highlight_score.state != "unavailable"
        or normalized.speaker_count.state != "unavailable"
        or normalized.emotional_tone.state != "unavailable"
        or bool(normalized.context_tags.value)
    )
    if not meaningful:
        return _fallback(normalized, "No transcript or optional selection signals were available; selected the conservative default.")

    features = _features(normalized)
    scored_families = []
    for family_order, family in enumerate(STYLE_FAMILIES):
        family_score, contributions = _family_score(family, features)
        variants = sorted(
            family.variants,
            key=lambda variant: (
                -_variant_score(variant, features),
                variant.id != family.default_variant_id,
                family.variants.index(variant),
            ),
        )
        variant = variants[0]
        score = family_score + 0.08 * _variant_score(variant, features)
        scored_families.append((score, family_order, family, variant, contributions))

    # Equal scores retain the stable registry family order and registered variant order.
    scored_families.sort(key=lambda item: (-item[0], item[1]))
    best_score, _, family, variant, contributions = scored_families[0]
    runner_up = scored_families[1][0]
    margin = max(0.0, best_score - runner_up)
    confidence = min(0.95, 0.35 + margin)

    reasons: list[str] = []
    for feature_name, contribution in contributions:
        if contribution <= 0:
            continue
        label = FEATURE_LABELS.get(feature_name)
        if label and label not in reasons:
            reasons.append(label)
        if len(reasons) == 2:
            break
    if variant.selection_characteristics:
        matched = [
            feature for characteristic in variant.selection_characteristics
            if (feature := _characteristic_fit(characteristic, features)) is not None and feature >= 0.5
        ]
        for characteristic in matched:
            label = FEATURE_LABELS.get(characteristic)
            if label and label not in reasons:
                reasons.append(label)
            if len(reasons) == 3:
                break
    if not reasons:
        reasons.append("The registered style best matches the available clip duration and transcript cues.")

    used_signal_names = [
        name for name, signal in (
            ("speaking_rate_wpm", normalized.speaking_rate_wpm),
            ("highlight_score", normalized.highlight_score),
            ("question_density", normalized.question_density),
            ("first_person_story_signal", normalized.first_person_story_signal),
            ("explanatory_language_signal", normalized.explanatory_language_signal),
            ("expressive_punctuation_signal", normalized.expressive_punctuation_signal),
            ("speaker_count", normalized.speaker_count),
            ("emotional_tone", normalized.emotional_tone),
            ("context_tags", normalized.context_tags),
        ) if signal.state != "unavailable"
    ]
    if normalized.highlight_metadata is not None:
        used_signal_names.append("highlight_metadata")
    used = tuple(sorted(used_signal_names))
    all_signal_names = {
        "speaking_rate_wpm", "highlight_score", "question_density", "first_person_story_signal",
        "explanatory_language_signal", "expressive_punctuation_signal", "speaker_count",
        "emotional_tone", "context_tags", "highlight_metadata",
    }
    selection = StyleSelection(
        family_id=family.id,
        variant_id=variant.id,
        confidence=round(confidence, 4),
        method="deterministic_rules_v1",
        reasons=tuple(reasons[:4]),
        used_signals=used,
        unavailable_signals=tuple(sorted(all_signal_names - set(used))),
    )
    return EditingDecision(
        selection=selection,
        configuration=configuration_for_variant(variant.id),
        analysis=normalized,
    )
