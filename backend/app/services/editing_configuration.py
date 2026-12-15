"""Versioned JSON contract for renderer-neutral editing decisions."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, model_validator

from app.services.style_registry import get_style_family, get_style_variant


AspectRatio = Literal["9:16", "16:9", "1:1"]
CaptionAnimation = Literal[
    "gentle_fade", "line_fade", "phrase_reveal", "word_pop", "keyword_emphasis", "none"
]
CaptionPosition = Literal["lower_third", "center", "upper_third"]
TypographyPreset = Literal[
    "clean_sans", "editorial_sans", "editorial_serif", "bold_sans", "cinematic_sans", "luxury_serif"
]
CameraMovement = Literal[
    "static", "steady_reframe", "subtle_push_in", "slow_drift", "slow_push_in",
    "micro_punch_in", "tracked_reframe",
]
MotionGraphicsPreset = Literal[
    "none", "audio_waveform", "accent_shapes", "soft_light", "chapter_card",
    "callout_minimal", "callout_cards", "kinetic_titles",
]
TransitionPreset = Literal["clean_cut", "quick_cut", "cross_dissolve", "dip_to_black", "graphic_wipe"]
SoundDesignPreset = Literal[
    "podcast_clean", "podcast_punch", "cinematic_warm", "cinematic_build",
    "explainer_light", "minimal_natural", "social_punch", "luxury_ambient",
]
BRollStrategy = Literal["none", "motion_graphics_only", "licensed_local_when_available"]


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CaptionConfiguration(ContractModel):
    enabled: StrictBool = True
    animation_preset: CaptionAnimation = "gentle_fade"
    keyword_highlighting: StrictBool = False
    position: CaptionPosition = "lower_third"
    typography_preset: TypographyPreset = "clean_sans"


class CameraConfiguration(ContractModel):
    movement_preset: CameraMovement = "static"
    intensity: float = Field(default=0.0, strict=True, ge=0.0, le=1.0, allow_inf_nan=False)


class MotionGraphicsConfiguration(ContractModel):
    preset: MotionGraphicsPreset = "none"
    enabled: StrictBool = False


class SoundDesignConfiguration(ContractModel):
    preset: SoundDesignPreset = "minimal_natural"
    enabled: StrictBool = True


class EditingConfiguration(ContractModel):
    """Safe, compact renderer inputs; no paths or executable code are accepted."""

    schema_version: Literal[1] = 1
    style_family_id: StrictStr = "minimal_editorial"
    style_variant_id: StrictStr = "editorial_classic"
    aspect_ratio: AspectRatio = "9:16"
    captions: CaptionConfiguration = Field(default_factory=CaptionConfiguration)
    camera: CameraConfiguration = Field(default_factory=CameraConfiguration)
    motion_graphics: MotionGraphicsConfiguration = Field(default_factory=MotionGraphicsConfiguration)
    transition_preset: TransitionPreset = "clean_cut"
    sound_design: SoundDesignConfiguration = Field(default_factory=SoundDesignConfiguration)
    b_roll_strategy: BRollStrategy = "none"

    @model_validator(mode="after")
    def validate_registered_style(self):
        family = get_style_family(self.style_family_id)
        variant = get_style_variant(self.style_variant_id)
        if family is None:
            raise ValueError("Unknown style family ID.")
        if variant is None:
            raise ValueError("Unknown style variant ID.")
        if variant.family_id != family.id:
            raise ValueError("Style variant does not belong to the selected family.")
        return self


def configuration_for_variant(
    variant_id: str,
    *,
    aspect_ratio: AspectRatio = "9:16",
) -> EditingConfiguration:
    variant = get_style_variant(variant_id)
    if variant is None:
        raise ValueError("Unknown style variant ID.")
    defaults = variant.defaults
    return EditingConfiguration(
        style_family_id=variant.family_id,
        style_variant_id=variant.id,
        aspect_ratio=aspect_ratio,
        captions=CaptionConfiguration(
            animation_preset=defaults.caption_animation,
            keyword_highlighting=defaults.caption_animation in {"word_pop", "keyword_emphasis"},
            position=defaults.caption_position,
            typography_preset=defaults.typography_preset,
        ),
        camera=CameraConfiguration(
            movement_preset=defaults.camera_movement,
            intensity=defaults.camera_intensity,
        ),
        motion_graphics=MotionGraphicsConfiguration(
            preset=defaults.motion_graphics_preset,
            enabled=defaults.motion_graphics_preset != "none",
        ),
        transition_preset=defaults.transition_preset,
        sound_design=SoundDesignConfiguration(
            preset=defaults.sound_design_preset,
            enabled=True,
        ),
        b_roll_strategy=defaults.b_roll_strategy,
    )
