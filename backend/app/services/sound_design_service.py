"""Conservative deterministic planning for optional local audio layers."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class AudioLayer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    asset_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    asset_file: str | None = Field(default=None, pattern=r"^assets/[0-9a-f]{32}\.[a-z0-9]{1,8}$")
    role: Literal["music", "ambience", "sfx"]
    start: float = Field(ge=0, allow_inf_nan=False)
    duration: float = Field(gt=0, le=90, allow_inf_nan=False)
    volume: float = Field(gt=0, le=0.35, allow_inf_nan=False)
    fade_in: float = Field(ge=0, le=5, allow_inf_nan=False)
    fade_out: float = Field(ge=0, le=5, allow_inf_nan=False)
    duck_under_speech: bool = False
    rationale: str = Field(max_length=160)


class SoundDesignPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: bool = True
    duration: float = Field(gt=0, le=90, allow_inf_nan=False)
    source_gain: float = Field(ge=0.5, le=1.0, allow_inf_nan=False)
    layers: tuple[AudioLayer, ...] = Field(max_length=4)
    ducking: Literal["speech_sidechain", "none"] = "speech_sidechain"
    limiter: Literal["sample_peak_0_95"] = "sample_peak_0_95"
    rationale: str = Field(max_length=240)

    @model_validator(mode="after")
    def validate_mix_bounds(self):
        if not self.enabled and self.layers:
            raise ValueError("Disabled sound design cannot contain audio layers.")
        if any(layer.start + layer.duration > self.duration + 0.001 or layer.fade_in > layer.duration or layer.fade_out > layer.duration for layer in self.layers):
            raise ValueError("Audio layer timing and fades must fit within the clip.")
        if len({layer.asset_id for layer in self.layers}) != len(self.layers):
            raise ValueError("Sound design cannot reuse the same asset in multiple roles.")
        return self


STYLE_AUDIO_TAGS = {
    "kinetic_podcast": {"podcast", "energetic"},
    "cinematic_storytelling": {"cinematic", "story"},
    "modern_explainer": {"explainer", "educational"},
    "minimal_editorial": {"minimal", "neutral"},
    "dynamic_social": {"social", "energetic"},
    "premium_luxury": {"luxury", "ambient"},
}


def create_sound_design_plan(
    *, duration: float, style_family_id: str, enabled: bool, assets: list[dict],
    preferred_tags: list[str] | None = None, transition_preset: str = "clean_cut",
) -> SoundDesignPlan:
    if not enabled:
        return SoundDesignPlan(enabled=False, duration=duration, source_gain=1.0, layers=(), ducking="none", rationale="Optional sound design is disabled; renderer preserves source audio.")
    preferences = {tag.casefold() for tag in (preferred_tags or [])}

    def candidates(category: str):
        result = []
        for asset in assets:
            if (asset.get("category") != category or not asset.get("approved_for_use")
                    or asset.get("rights_status") in {"unverified", "prohibited"}):
                continue
            tags = {str(tag).casefold() for tag in asset.get("tags", [])}
            score = len(tags & preferences) * 4 + (2 if style_family_id.casefold() in tags else 0)
            score += len(tags & STYLE_AUDIO_TAGS.get(style_family_id, set())) * 2
            if category == "sfx" and "transition" in tags:
                score += 1
            if category == "music" and score == 0 and not tags.intersection({"background", "instrumental", "music"}):
                continue
            if category == "sfx" and "transition" not in tags:
                continue
            result.append((-score, asset.get("relative_path", ""), asset))
        return sorted(result, key=lambda item: (item[0], item[1]))

    layers: list[AudioLayer] = []
    music = candidates("music")
    if music:
        asset = music[0][2]
        play_duration = duration
        layers.append(AudioLayer(
            asset_id=asset["asset_id"], role="music", start=0, duration=play_duration,
            volume=0.16, fade_in=min(1.0, play_duration / 4), fade_out=min(2.0, play_duration / 3),
            duck_under_speech=True, rationale="Approved local music selected by registered style and optional tag metadata.",
        ))

    # Ambience is opt-in through a matching caller tag or explicit style metadata.
    ambience = candidates("ambience")
    if ambience and ("ambience" in preferences or "ambient" in preferences or style_family_id in {"cinematic_storytelling", "premium_luxury"}):
        asset = ambience[0][2]
        layers.append(AudioLayer(
            asset_id=asset["asset_id"], role="ambience", start=0,
            duration=duration, volume=0.06,
            fade_in=min(1.5, duration / 4), fade_out=min(2.0, duration / 3), duck_under_speech=True,
            rationale="Subtle approved ambience selected for an explicitly ambient preference or compatible style.",
        ))

    # Effects are used only for an explicitly configured non-cut transition.
    effects = candidates("sfx")
    if effects and transition_preset in {"cross_dissolve", "dip_to_black", "graphic_wipe", "quick_cut"}:
        asset = effects[0][2]
        effect_duration = min(duration, float(asset.get("duration_seconds") or 0.8), 2.0)
        layers.append(AudioLayer(
            asset_id=asset["asset_id"], role="sfx", start=0, duration=max(0.1, effect_duration),
            volume=0.12, fade_in=0, fade_out=min(0.4, effect_duration / 2), duck_under_speech=False,
            rationale="Transition effect aligned with the registered clip transition at its opening boundary.",
        ))
    return SoundDesignPlan(
        duration=duration, source_gain=0.9, layers=tuple(layers),
        ducking="speech_sidechain" if layers else "none",
        rationale="Optional approved local layers are bounded and ducked under source speech; missing categories remain silent.",
    )

