import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

import app.main as main
from app.services.clip_analysis_service import (
    TranscriptValidationError,
    analyze_clip,
)
from app.services.editing_configuration import EditingConfiguration, configuration_for_variant
from app.services.editing_director import EditingDecision, select_style
from app.services.style_registry import FAMILY_BY_ID, STYLE_FAMILIES, VARIANT_BY_ID


def transcript(duration=60.0, segments=None):
    if segments is None:
        segments = [
            {"start": 0.0, "end": 4.0, "text": "I remember when we tried this for the first time."},
            {"start": 7.0, "end": 11.0, "text": "For example, this means the next step explains the result."},
        ]
    return {"language": "en", "duration": duration, "segments": segments}


class StyleRegistryTests(unittest.TestCase):
    def test_registry_has_all_candidate_families_and_unique_stable_ids(self):
        self.assertEqual(set(FAMILY_BY_ID), {
            "kinetic_podcast", "cinematic_storytelling", "modern_explainer",
            "minimal_editorial", "dynamic_social", "premium_luxury",
        })
        self.assertEqual(len(FAMILY_BY_ID), len(STYLE_FAMILIES))
        all_variants = [variant for family in STYLE_FAMILIES for variant in family.variants]
        self.assertEqual(len({variant.id for variant in all_variants}), len(all_variants))
        self.assertEqual(len(VARIANT_BY_ID), len(all_variants))
        self.assertTrue(all(len(family.variants) >= 2 for family in STYLE_FAMILIES))

    def test_each_variant_has_complete_metadata_and_valid_default_configuration(self):
        for family in STYLE_FAMILIES:
            self.assertTrue(family.name and family.description and family.default_variant_id)
            for variant in family.variants:
                with self.subTest(variant=variant.id):
                    self.assertEqual(variant.family_id, family.id)
                    self.assertTrue(variant.name and variant.description and variant.tags)
                    self.assertTrue(variant.supported_clip_characteristics)
                    self.assertEqual(configuration_for_variant(variant.id).style_variant_id, variant.id)


class ClipAnalysisTests(unittest.TestCase):
    def test_calculates_pace_and_transcript_heuristics_for_selected_interval(self):
        result = analyze_clip(
            transcript(20, [
                {"start": 0.0, "end": 4.0, "text": "I explain how this works, for example."},
                {"start": 10.0, "end": 14.0, "text": "Why did we change it?"},
            ]),
            clip_start=0.0,
            clip_end=10.0,
        )
        self.assertEqual(result.valid_segment_count, 1)
        self.assertEqual(result.speaking_rate_wpm.state, "heuristic")
        self.assertEqual(result.speaking_rate_wpm.value, 105.0)
        self.assertEqual(result.question_density.value, 0.0)
        self.assertEqual(result.first_person_story_signal.value, 1.0)
        self.assertEqual(result.explanatory_language_signal.value, 1.0)
        self.assertEqual(result.emotional_tone.state, "unavailable")
        self.assertEqual(result.speaker_count.state, "unavailable")

    def test_preserves_supplied_highlight_metadata_without_inventing_signals(self):
        metadata = {
            "rank": 2,
            "score": 81.5,
            "score_components": {"pace_change": 0.6},
            "reasons": ["Ranks high by local transcript signals."],
        }
        result = analyze_clip(transcript(), highlight_metadata=metadata, speaker_count=2)
        self.assertEqual(result.highlight_score.value, 81.5)
        self.assertEqual(result.highlight_score.state, "heuristic")
        self.assertEqual(result.highlight_metadata.rank, 2)
        self.assertEqual(result.highlight_metadata.score_components["pace_change"], 0.6)
        self.assertEqual(result.speaker_count.value, 2)
        self.assertEqual(result.speaker_count.state, "known")

    def test_accepts_existing_highlight_candidate_shape_and_checks_its_interval(self):
        candidate = {
            "id": "candidate-001", "rank": 1, "start": 0.0, "end": 10.0, "duration": 10.0,
            "score": 72.5, "score_components": {"pace_change": 0.4},
            "reasons": ["Speaking pace differs from typical pace."],
            "transcript_excerpt": "A short synthetic excerpt.",
        }
        source = transcript(20, [{"start": 0, "end": 10, "text": "A short synthetic excerpt."}])
        result = analyze_clip(source, clip_start=0, clip_end=10, highlight_metadata=candidate)
        self.assertEqual(result.highlight_metadata.id, "candidate-001")
        self.assertEqual(result.highlight_metadata.transcript_excerpt, "A short synthetic excerpt.")
        with self.assertRaises(TranscriptValidationError):
            analyze_clip(source, clip_start=0, clip_end=10,
                         highlight_metadata={**candidate, "start": 1.0})

    def test_incomplete_transcript_marks_text_signals_unavailable(self):
        result = analyze_clip(transcript(10, []))
        self.assertFalse(result.transcript_available)
        self.assertEqual(result.speaking_rate_wpm.state, "unavailable")
        self.assertEqual(result.first_person_story_signal.state, "unavailable")
        self.assertIn("empty_transcript", result.normalization_warnings)

    def test_malformed_envelope_and_invalid_overrides_are_rejected(self):
        with self.assertRaises(TranscriptValidationError):
            analyze_clip({"duration": float("nan"), "segments": []})
        with self.assertRaises(TranscriptValidationError):
            analyze_clip(transcript(), clip_start=True)
        with self.assertRaises(TranscriptValidationError):
            analyze_clip(transcript(), highlight_score=101)
        with self.assertRaises(TranscriptValidationError):
            analyze_clip(transcript(), speaker_count=0)
        with self.assertRaises(TranscriptValidationError):
            analyze_clip(transcript(), highlight_metadata={"score": 50, "extra": "not allowed"})


class EditingDirectorTests(unittest.TestCase):
    def test_clip_characteristics_select_distinct_families_independently(self):
        fast_social = analyze_clip(
            transcript(15, [{"start": 0.0, "end": 5.0, "text": "Why did this happen? That is surprising! We changed everything!!!"}]),
            highlight_metadata={"score": 98.0, "reasons": ["Strong local highlight score."]},
            speaker_count=3,
        )
        explainer = analyze_clip(
            transcript(45, [{"start": 0.0, "end": 5.0, "text": "For example, this means the steps explain how the process works."}]),
            context_tags=["education"],
        )
        story = analyze_clip(
            transcript(80, [{"start": 0.0, "end": 5.0, "text": "I remember when we first arrived, and I felt the story shift."}]),
            context_tags=["storytelling"],
        )
        self.assertEqual(select_style(fast_social).selection.family_id, "dynamic_social")
        self.assertEqual(select_style(explainer).selection.family_id, "modern_explainer")
        self.assertEqual(select_style(story).selection.family_id, "cinematic_storytelling")

    def test_dialogue_and_explicit_premium_tone_select_their_registered_families(self):
        dialogue = analyze_clip(
            transcript(30, [{"start": 0, "end": 5, "text": "Why did the guest change their mind? What happened next?"}]),
            speaker_count=2,
        )
        premium = analyze_clip(
            transcript(70, [{"start": 0, "end": 5, "text": "A calm polished product story with careful measured narration."}]),
            context_tags=["luxury"],
            emotional_tone="warm",
        )
        self.assertEqual(select_style(dialogue).selection.family_id, "kinetic_podcast")
        self.assertEqual(select_style(premium).selection.family_id, "premium_luxury")

    def test_highlight_metadata_pace_component_can_change_style_fit(self):
        source = transcript(25, [{"start": 0, "end": 5, "text": "The guest gives a clear answer to the question."}])
        result = analyze_clip(source, clip_start=0, clip_end=10, highlight_metadata={
            "rank": 1, "start": 0.0, "end": 10.0, "duration": 10.0, "score": 68.0,
            "score_components": {"pace_change": 0.9, "expressiveness": 0.1},
            "reasons": ["Speaking pace differs from typical pace."],
        })
        decision = select_style(result)
        self.assertIn("highlight_metadata", decision.selection.used_signals)
        self.assertEqual(result.highlight_metadata.score_components["pace_change"], 0.9)

    def test_selection_is_deterministic_and_has_inspectable_confidence(self):
        analysis = analyze_clip(transcript(), highlight_score=76)
        first = select_style(analysis)
        second = select_style(analysis.model_dump(mode="json"))
        self.assertEqual(first.model_dump(mode="json"), second.model_dump(mode="json"))
        self.assertGreaterEqual(first.selection.confidence, 0)
        self.assertLessEqual(first.selection.confidence, 1)
        self.assertIn("not a probability", first.selection.confidence_meaning)
        self.assertTrue(first.selection.reasons)

    def test_ties_follow_registry_order_and_variant_default(self):
        analysis = analyze_clip(transcript())
        with patch("app.services.editing_director._family_score", return_value=(0.5, [])), patch(
            "app.services.editing_director._variant_score", return_value=0.0
        ):
            decision = select_style(analysis)
        self.assertEqual(decision.selection.family_id, STYLE_FAMILIES[0].id)
        self.assertEqual(decision.selection.variant_id, STYLE_FAMILIES[0].default_variant_id)

    def test_missing_or_invalid_analysis_uses_safe_registered_fallback(self):
        missing = select_style(analyze_clip(transcript(10, [])))
        invalid = select_style({"schema_version": 50})
        self.assertEqual(missing.selection.family_id, "minimal_editorial")
        self.assertEqual(missing.selection.method, "safe_fallback_v1")
        self.assertEqual(invalid.selection.variant_id, "editorial_classic")
        self.assertEqual(invalid.configuration.style_variant_id, "editorial_classic")

    def test_decision_separates_rule_metadata_from_render_inputs(self):
        decision = select_style(analyze_clip(transcript()))
        self.assertIsInstance(decision, EditingDecision)
        self.assertNotIn("reasons", decision.configuration.model_dump())
        self.assertTrue(decision.selection.reasons)


class EditingConfigurationTests(unittest.TestCase):
    def test_configuration_json_round_trip_and_safe_defaults(self):
        value = configuration_for_variant("social_hook")
        encoded = value.model_dump_json()
        restored = EditingConfiguration.model_validate_json(encoded)
        self.assertEqual(restored, value)
        self.assertEqual(restored.schema_version, 1)
        self.assertEqual(restored.aspect_ratio, "9:16")

    def test_rejects_unknown_ids_mismatched_family_extra_path_and_invalid_values(self):
        base = configuration_for_variant("editorial_classic").model_dump(mode="json")
        invalids = [
            {**base, "style_family_id": "unknown"},
            {**base, "style_variant_id": "not_registered"},
            {**base, "style_family_id": "dynamic_social"},
            {**base, "camera": {"movement_preset": "static", "intensity": 1.1}},
            {**base, "camera": {"movement_preset": "static", "intensity": "0.4"}},
            {**base, "input_path": "C:/arbitrary/video.mp4"},
            {**base, "schema_version": 2},
            {**base, "captions": {**base["captions"], "animation_preset": "run_js"}},
        ]
        for value in invalids:
            with self.subTest(value=value), self.assertRaises(ValidationError):
                EditingConfiguration.model_validate(value)


class EditingDirectorApiTests(unittest.TestCase):
    def test_director_endpoint_returns_decision_and_configuration(self):
        client = TestClient(main.app)
        response = client.post("/editing/direct", json={
            "transcription": transcript(20, [{"start": 0, "end": 5, "text": "For example, this explains the result."}]),
            "clip_start": 0,
            "clip_end": 10,
            "context_tags": ["education"],
        })
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["selection"]["family_id"], "modern_explainer")
        self.assertEqual(payload["configuration"]["schema_version"], 1)
        self.assertEqual(payload["analysis"]["speaker_count"]["state"], "unavailable")

    def test_director_endpoint_rejects_malformed_transcript_and_extra_paths(self):
        client = TestClient(main.app)
        malformed = client.post("/editing/direct", json={"transcription": {"duration": 0, "segments": []}})
        extra_path = client.post("/editing/direct", json={"transcription": transcript(), "input_path": "D:/media.mp4"})
        self.assertEqual(malformed.status_code, 422)
        self.assertEqual(extra_path.status_code, 422)


if __name__ == "__main__":
    unittest.main()
