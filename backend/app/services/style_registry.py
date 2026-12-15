"""Renderer-independent editing style families and registered variants."""

from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping


@dataclass(frozen=True)
class StyleDefaults:
    caption_animation: str
    caption_position: str
    typography_preset: str
    camera_movement: str
    camera_intensity: float
    motion_graphics_preset: str
    transition_preset: str
    sound_design_preset: str
    b_roll_strategy: str


@dataclass(frozen=True)
class StyleVariant:
    id: str
    family_id: str
    name: str
    description: str
    supported_clip_characteristics: tuple[str, ...]
    defaults: StyleDefaults
    tags: tuple[str, ...]
    selection_characteristics: tuple[str, ...]


@dataclass(frozen=True)
class StyleFamily:
    id: str
    name: str
    description: str
    default_variant_id: str
    variants: tuple[StyleVariant, ...]


def _variant(
    family_id: str,
    variant_id: str,
    name: str,
    description: str,
    supported: tuple[str, ...],
    defaults: StyleDefaults,
    tags: tuple[str, ...],
    characteristics: tuple[str, ...],
) -> StyleVariant:
    return StyleVariant(
        id=variant_id,
        family_id=family_id,
        name=name,
        description=description,
        supported_clip_characteristics=supported,
        defaults=defaults,
        tags=tags,
        selection_characteristics=characteristics,
    )


_FAMILY_DATA = (
    (
        "kinetic_podcast", "Kinetic Podcast",
        "Energetic, speech-led treatment for lively conversations.",
        (
            _variant(
                "kinetic_podcast", "kinetic_conversation", "Conversation",
                "Keeps conversational exchanges readable while emphasizing speaker turns.",
                ("multiple speakers", "question-led dialogue", "steady to brisk speech"),
                StyleDefaults("phrase_reveal", "lower_third", "bold_sans", "subtle_push_in", 0.30,
                              "audio_waveform", "clean_cut", "podcast_clean", "licensed_local_when_available"),
                ("podcast", "conversation", "readable"), ("multi_speaker", "question_rich"),
            ),
            _variant(
                "kinetic_podcast", "kinetic_punchy", "Punchy",
                "Uses quicker caption emphasis for compact, high-energy moments.",
                ("short clips", "brisk speech", "strong highlight signal"),
                StyleDefaults("word_pop", "lower_third", "bold_sans", "micro_punch_in", 0.48,
                              "accent_shapes", "quick_cut", "podcast_punch", "licensed_local_when_available"),
                ("podcast", "energetic", "short-form"), ("fast_pace", "short_clip", "high_highlight"),
            ),
        ),
    ),
    (
        "cinematic_storytelling", "Cinematic Storytelling",
        "Measured visual emphasis for personal stories and reflective moments.",
        (
            _variant(
                "cinematic_storytelling", "cinematic_reflective", "Reflective",
                "Favors restrained captions and gradual motion for first-person narration.",
                ("first-person narration", "longer beats", "measured speech"),
                StyleDefaults("gentle_fade", "lower_third", "editorial_serif", "slow_drift", 0.24,
                              "soft_light", "cross_dissolve", "cinematic_warm", "licensed_local_when_available"),
                ("story", "reflective", "measured"), ("first_person", "long_clip", "calm_pace"),
            ),
            _variant(
                "cinematic_storytelling", "cinematic_reveal", "Reveal",
                "Builds a gradual reveal around a strongly ranked or expressive beat.",
                ("highlights with a clear narrative beat", "expressive delivery"),
                StyleDefaults("phrase_reveal", "center", "cinematic_sans", "slow_push_in", 0.38,
                              "chapter_card", "dip_to_black", "cinematic_build", "licensed_local_when_available"),
                ("story", "reveal", "dramatic-pacing"), ("high_highlight", "expressive"),
            ),
        ),
    ),
    (
        "modern_explainer", "Modern Explainer",
        "Clear, information-forward treatment for explanatory speech.",
        (
            _variant(
                "modern_explainer", "explainer_clear", "Clear",
                "Prioritizes legible captions and restrained visual support.",
                ("explanatory language", "examples", "steady pacing"),
                StyleDefaults("line_fade", "lower_third", "clean_sans", "steady_reframe", 0.18,
                              "callout_minimal", "clean_cut", "explainer_light", "motion_graphics_only"),
                ("explanation", "clear", "educational"), ("informative", "calm_pace"),
            ),
            _variant(
                "modern_explainer", "explainer_annotated", "Annotated",
                "Adds simple registered callouts when explanatory or question-led cues are present.",
                ("question-led explanations", "examples", "high information density"),
                StyleDefaults("keyword_emphasis", "lower_third", "clean_sans", "subtle_push_in", 0.26,
                              "callout_cards", "graphic_wipe", "explainer_light", "motion_graphics_only"),
                ("explanation", "callouts", "structured"), ("informative", "question_rich"),
            ),
        ),
    ),
    (
        "minimal_editorial", "Minimal Editorial",
        "Quiet, legible presentation with limited movement and decoration.",
        (
            _variant(
                "minimal_editorial", "editorial_classic", "Classic",
                "Uses steady framing and low-distraction captions for a broad range of clips.",
                ("uncertain or mixed signals", "measured speech", "general editorial use"),
                StyleDefaults("gentle_fade", "lower_third", "clean_sans", "static", 0.0,
                              "none", "clean_cut", "minimal_natural", "none"),
                ("minimal", "editorial", "safe-default"), ("low_signal", "calm_pace"),
            ),
            _variant(
                "minimal_editorial", "editorial_compact", "Compact",
                "Keeps a short clip visually simple and avoids unnecessary transitions.",
                ("short clips", "sparse transcript", "mixed signals"),
                StyleDefaults("line_fade", "lower_third", "editorial_sans", "static", 0.0,
                              "none", "clean_cut", "minimal_natural", "none"),
                ("minimal", "compact", "unobtrusive"), ("short_clip", "low_signal"),
            ),
        ),
    ),
    (
        "dynamic_social", "Dynamic Social",
        "Fast, compact emphasis for short and expressive social clips.",
        (
            _variant(
                "dynamic_social", "social_hook", "Hook",
                "Emphasizes a short, strongly ranked opening beat.",
                ("short clips", "strong highlight signal", "expressive punctuation"),
                StyleDefaults("word_pop", "center", "bold_sans", "micro_punch_in", 0.58,
                              "kinetic_titles", "quick_cut", "social_punch", "licensed_local_when_available"),
                ("social", "hook", "short-form"), ("short_clip", "high_highlight", "expressive"),
            ),
            _variant(
                "dynamic_social", "social_burst", "Burst",
                "Uses energetic but bounded motion for brisk, question-rich clips.",
                ("brisk speech", "question-led clips", "high energy"),
                StyleDefaults("phrase_reveal", "lower_third", "bold_sans", "tracked_reframe", 0.52,
                              "accent_shapes", "graphic_wipe", "social_punch", "licensed_local_when_available"),
                ("social", "energetic", "conversation"), ("fast_pace", "question_rich", "expressive"),
            ),
        ),
    ),
    (
        "premium_luxury", "Premium Luxury",
        "Restrained, spacious presentation for calm and polished delivery.",
        (
            _variant(
                "premium_luxury", "luxury_refined", "Refined",
                "Uses restrained typography, subtle motion, and quiet sound design.",
                ("measured speech", "calm delivery", "longer beats"),
                StyleDefaults("gentle_fade", "lower_third", "luxury_serif", "slow_drift", 0.16,
                              "soft_light", "cross_dissolve", "luxury_ambient", "licensed_local_when_available"),
                ("premium", "calm", "refined"), ("calm_pace", "long_clip"),
            ),
            _variant(
                "premium_luxury", "luxury_cinematic", "Cinematic",
                "Pairs composed framing with subtle title treatment for polished storytelling.",
                ("longer clips", "first-person or reflective material"),
                StyleDefaults("phrase_reveal", "center", "luxury_serif", "slow_push_in", 0.22,
                              "chapter_card", "dip_to_black", "luxury_ambient", "licensed_local_when_available"),
                ("premium", "cinematic", "story"), ("first_person", "long_clip", "high_highlight"),
            ),
        ),
    ),
)


STYLE_FAMILIES: tuple[StyleFamily, ...] = tuple(
    StyleFamily(
        id=family_id,
        name=name,
        description=description,
        default_variant_id=variants[0].id,
        variants=variants,
    )
    for family_id, name, description, variants in _FAMILY_DATA
)
FAMILY_BY_ID: Mapping[str, StyleFamily] = MappingProxyType(
    {family.id: family for family in STYLE_FAMILIES}
)
VARIANT_BY_ID: Mapping[str, StyleVariant] = MappingProxyType(
    {variant.id: variant for family in STYLE_FAMILIES for variant in family.variants}
)


def get_style_family(family_id: str) -> StyleFamily | None:
    return FAMILY_BY_ID.get(family_id)


def get_style_variant(variant_id: str) -> StyleVariant | None:
    return VARIANT_BY_ID.get(variant_id)
