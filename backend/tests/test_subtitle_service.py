import math
import unittest
from unittest.mock import patch

from app.services.subtitle_service import (
    MAX_SUBTITLE_SEGMENTS,
    MAX_SUBTITLE_TEXT_CHARS,
    MAX_SUBTITLE_WORDS,
    SubtitleTemplateSettings,
    SubtitleValidationError,
    generate_subtitles,
    prepare_subtitles,
    render_ass,
)


def sample_transcript():
    return {
        "duration": 8.0,
        "segments": [{
            "start": 0.5,
            "end": 3.0,
            "text": "Hello, brave world!",
            "words": [
                {"start": 0.5, "end": 1.0, "word": "Hello,"},
                {"start": 1.05, "end": 1.45, "word": "brave"},
                {"start": 1.5, "end": 2.0, "word": "world!"},
            ],
        }],
    }


class SubtitleGenerationTests(unittest.TestCase):
    def test_word_timestamps_are_preferred_and_grouped_into_readable_srt_cues(self):
        result = generate_subtitles(sample_transcript())
        self.assertEqual(result["mode"], "word")
        self.assertEqual(result["format"], "srt")
        self.assertEqual(result["cue_count"], 1)
        self.assertEqual(result["cues"][0]["text"], "Hello, brave world!")
        self.assertEqual(result["cues"][0]["start"], 0.5)
        self.assertEqual(result["cues"][0]["words"][1]["text"], "brave")
        self.assertIn("00:00:00,500 --> 00:00:02,000", result["srt"])

    def test_word_alignment_does_not_match_inside_a_different_word(self):
        transcript = {"duration": 4, "segments": [{
            "start": 0, "end": 3, "text": "cart art",
            "words": [{"start": 1, "end": 2, "word": "art"}],
        }]}
        document = prepare_subtitles(transcript)
        self.assertEqual(document.cues[0].text, "art")
        self.assertEqual(document.cues[0].words[0].char_start, 0)

    def test_segment_timing_fallback_preserves_unicode_and_punctuation(self):
        result = generate_subtitles({"duration": 5, "segments": [
            {"start": 1, "end": 3, "text": "你好，世界！ ¿Qué tal?"},
        ]})
        self.assertEqual(result["mode"], "segment")
        self.assertEqual(result["cues"][0]["text"], "你好，世界！ ¿Qué tal?")
        self.assertIn("你好，世界！ ¿Qué tal?", result["srt"])

    def test_empty_transcript_returns_valid_empty_document(self):
        result = generate_subtitles({"duration": 3, "segments": []})
        self.assertEqual(result["cues"], [])
        self.assertEqual(result["srt"], "")
        self.assertEqual(result["mode"], "segment")

    def test_invalid_and_out_of_duration_segments_are_skipped(self):
        document = prepare_subtitles({"duration": 5, "segments": [
            {"start": -1, "end": 1, "text": "negative"},
            {"start": 4, "end": 3, "text": "reversed"},
            {"start": math.nan, "end": 4, "text": "nan"},
            {"start": 6, "end": 7, "text": "after source"},
            {"start": 3, "end": 8, "text": "clamped"},
        ]})
        self.assertEqual(len(document.cues), 1)
        self.assertEqual(document.cues[0].start, 3)
        self.assertEqual(document.cues[0].end, 5)
        self.assertEqual(document.warnings["invalid_segment_time"], 3)
        self.assertEqual(document.warnings["segment_clipped_to_duration"], 1)

    def test_word_clip_boundaries_are_clipped_and_made_relative(self):
        result = generate_subtitles(sample_transcript(), clip_start=1, clip_end=2)
        self.assertEqual(result["clip_duration"], 1)
        self.assertAlmostEqual(result["cues"][0]["start"], 0.05)
        self.assertEqual(result["cues"][0]["end"], 1.0)
        self.assertEqual(result["cues"][0]["text"], "brave world!")

    def test_out_of_order_segments_are_sorted_and_overlapping_cues_trimmed(self):
        transcript = {"duration": 8, "segments": [
            {"start": 3, "end": 5, "text": "Later."},
            {"start": 1, "end": 4, "text": "Earlier."},
        ]}
        result = generate_subtitles(transcript)
        self.assertEqual(result["cues"][0]["text"], "Earlier.")
        self.assertEqual(result["cues"][0]["end"], 3)
        ordered = {"duration": 8, "segments": list(reversed(transcript["segments"]))}
        self.assertEqual(result, generate_subtitles(ordered))

    def test_overlapping_word_times_are_trimmed_to_next_word(self):
        transcript = sample_transcript()
        transcript["segments"][0]["words"][0]["end"] = 1.2
        document = prepare_subtitles(transcript)
        self.assertEqual(document.warnings["overlapping_words_trimmed"], 1)
        self.assertEqual(document.cues[0].words[0].end, document.cues[0].words[1].start)

    def test_malformed_word_times_fall_back_to_segment_caption(self):
        transcript = sample_transcript()
        transcript["segments"][0]["words"] = [
            {"start": -1, "end": 0, "word": "bad"},
        ]
        result = generate_subtitles(transcript)
        self.assertEqual(result["mode"], "segment")
        self.assertEqual(result["cues"][0]["text"], "Hello, brave world!")
        self.assertTrue(any(warning["code"] == "word_timestamps_unusable" for warning in result["warnings"]))

    def test_non_list_word_data_falls_back_to_segment_and_warns(self):
        transcript = sample_transcript()
        transcript["segments"][0]["words"] = {"unexpected": "shape"}
        result = generate_subtitles(transcript)
        self.assertEqual(result["mode"], "segment")
        self.assertTrue(any(warning["code"] == "invalid_word_list" for warning in result["warnings"]))

    def test_envelope_segment_word_and_text_limits_are_enforced(self):
        for value in (
            None,
            {"duration": 0, "segments": []},
            {"duration": math.inf, "segments": []},
            {"duration": 5, "segments": None},
            {"duration": 5, "segments": [None] * (MAX_SUBTITLE_SEGMENTS + 1)},
            {"duration": 5, "segments": [{"text": "x" * (MAX_SUBTITLE_TEXT_CHARS + 1)}]},
            {"duration": 5, "segments": [{
                "start": 0, "end": 1, "text": "word",
                "words": [{"start": 0, "end": 1, "word": "x"}] * (MAX_SUBTITLE_WORDS + 1),
            }]},
        ):
            with self.subTest(value_type=type(value).__name__):
                with self.assertRaises(SubtitleValidationError):
                    prepare_subtitles(value)

    def test_serialized_output_size_is_bounded(self):
        with patch("app.services.subtitle_service.MAX_SUBTITLE_OUTPUT_BYTES", 32):
            with self.assertRaises(SubtitleValidationError):
                prepare_subtitles({"duration": 5, "segments": [
                    {"start": 0, "end": 4, "text": "A caption that exceeds this output cap."},
                ]})

    def test_invalid_clip_boundaries_are_rejected(self):
        for start, end in ((-1, 2), (2, 2), (math.nan, 3)):
            with self.subTest(start=start, end=end):
                with self.assertRaises(SubtitleValidationError):
                    prepare_subtitles({"duration": 5, "segments": []}, clip_start=start, clip_end=end)

    def test_sub_millisecond_cues_are_skipped_instead_of_emitting_zero_length_srt(self):
        result = generate_subtitles({"duration": 1, "segments": [
            {"start": 0.0001, "end": 0.0002, "text": "tiny"},
            {"start": 0.1, "end": 0.5, "text": "visible"},
        ]})
        self.assertEqual([cue["text"] for cue in result["cues"]], ["visible"])
        self.assertTrue(any(warning["code"] == "cue_below_srt_precision" for warning in result["warnings"]))


class SubtitleTemplateTests(unittest.TestCase):
    def test_each_template_generates_distinct_valid_ass_styles(self):
        document = prepare_subtitles(sample_transcript())
        clean = render_ass(document, "clean")
        bold = render_ass(document, "bold")
        highlight = render_ass(document, "highlight")
        self.assertIn("Style: Default,Arial,48", clean)
        self.assertIn("WrapStyle: 0", clean)
        self.assertIn(",0,0,0,0,100,100", clean)
        self.assertIn(",1,0,0,0,100,100", bold)
        self.assertIn("\\c&H00FFD700&", highlight)
        self.assertEqual(len([line for line in highlight.splitlines() if line.startswith("Dialogue:")]), 3)

    def test_long_plain_caption_is_wrapped_including_unbroken_text(self):
        text = "A readable sentence " * 5 + "x" * 60
        document = prepare_subtitles({"duration": 5, "segments": [{"start": 0, "end": 4, "text": text}]})
        ass = render_ass(document, "clean")
        dialogue = next(line for line in ass.splitlines() if line.startswith("Dialogue:"))
        self.assertIn(r"\N", dialogue)
        self.assertNotIn("x" * 60, dialogue)

    def test_highlight_events_follow_word_intervals_and_leave_long_gaps_blank(self):
        transcript = sample_transcript()
        transcript["segments"][0]["words"][1]["start"] = 2.2
        transcript["segments"][0]["words"][1]["end"] = 2.5
        transcript["segments"][0]["words"][2]["start"] = 2.6
        transcript["segments"][0]["words"][2]["end"] = 2.9
        document = prepare_subtitles(transcript)
        events = [line for line in render_ass(document, "highlight").splitlines() if line.startswith("Dialogue:")]
        self.assertEqual(len(events), 3)
        self.assertIn("0:00:00.50,0:00:01.00", events[0])
        self.assertIn("0:00:00.50,0:00:01.00", events[0])
        self.assertIn("0:00:02.20,0:00:02.60", events[1])

    def test_ass_escapes_untrusted_override_syntax_and_newlines(self):
        text = "{\\an7}hello\nworld"
        document = prepare_subtitles({"duration": 4, "segments": [
            {"start": 0, "end": 3, "text": text},
        ]})
        ass = render_ass(document, "clean")
        self.assertIn(r"\{\\an7\}hello\Nworld", ass)
        self.assertNotIn("{\\an7}", ass)

    def test_long_cjk_and_unbroken_text_is_split_and_hard_wrapped(self):
        text = "界" * 100 + "UnbrokenEnglishWord" * 8
        document = prepare_subtitles({"duration": 8, "segments": [{"start": 0, "end": 8, "text": text}]})
        self.assertGreater(len(document.cues), 1)
        self.assertTrue(all(len(cue.text) <= 42 for cue in document.cues))
        self.assertIn("long_segment_split_for_layout", {item["code"] for item in document.to_dict()["warnings"]})
        ass = render_ass(document, "clean", SubtitleTemplateSettings(font_size=80, margin_vertical=320, margin_horizontal=120))
        events = [line for line in ass.splitlines() if line.startswith("Dialogue:")]
        self.assertTrue(events)
        self.assertTrue(all("\\N" in line for line in events))
        self.assertIn("{\\fs", events[0], "long CJK captions should shrink to fit both safe margins")
        self.assertEqual("".join(cue.text for cue in document.cues), text)

    def test_highlighted_cjk_cue_hard_wraps_without_losing_word_color_tags(self):
        text = "界" * 40
        document = prepare_subtitles({"duration": 8, "segments": [{"start": 0, "end": 8, "text": text, "words": [{"start": 0.2, "end": 0.8, "word": text}]}]})
        ass = render_ass(document, "highlight", SubtitleTemplateSettings(font_size=80, margin_vertical=320, margin_horizontal=48))
        event = next(line for line in ass.splitlines() if line.startswith("Dialogue:"))
        self.assertIn("\\N", event)
        self.assertIn("{\\c", event)

    def test_template_identifiers_and_settings_are_validated(self):
        with self.assertRaises(SubtitleValidationError):
            render_ass(prepare_subtitles(sample_transcript()), "system")
        for settings in (
            {"font_size": 10},
            {"margin_vertical": 500},
            {"text_color": "#fff;\nDialogue:"},
            {"outline_width": 7},
            {"alignment": 7},
        ):
            with self.subTest(settings=settings):
                with self.assertRaises(SubtitleValidationError):
                    SubtitleTemplateSettings(**settings)

    def test_optional_background_and_horizontal_margin_are_applied_to_ass_style(self):
        document = prepare_subtitles(sample_transcript())
        ass = render_ass(document, "clean", SubtitleTemplateSettings(
            margin_horizontal=72,
            background=True,
            background_color="#123456",
            background_opacity=80,
        ))
        style = next(line for line in ass.splitlines() if line.startswith("Style: Default,"))
        self.assertEqual(style.split(",")[6], "&H33563412")
        self.assertEqual(style.split(",")[15], "3")
        self.assertEqual(style.split(",")[19:21], ["72", "72"])


if __name__ == "__main__":
    unittest.main()
