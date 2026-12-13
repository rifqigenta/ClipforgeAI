import asyncio
import json
import math
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import app.main as main
from app.services.highlight_service import (
    MAX_SEGMENT_TEXT_CHARS,
    MAX_TRANSCRIPT_SEGMENTS,
    MAX_TRANSCRIPT_TEXT_CHARS,
    SCORING_WEIGHTS,
    HighlightConfig,
    TranscriptValidationError,
    analyze_transcript,
)


def make_transcript(duration=90.0, segments=None):
    if segments is None:
        segments = [
            {"start": 2.0, "end": 6.0, "text": "We talked about an ordinary afternoon."},
            {"start": 12.0, "end": 16.0, "text": "The next part was mostly routine."},
            {"start": 21.0, "end": 23.0, "text": "Why did the whole room suddenly go quiet?!"},
            {
                "start": 23.2,
                "end": 28.0,
                "text": "Nobody expected the device to produce a completely different result.",
            },
            {"start": 37.0, "end": 41.0, "text": "We continued with another example."},
            {"start": 52.0, "end": 56.0, "text": "That was the end of the discussion."},
        ]
    return {"duration": duration, "segments": segments}


class HighlightServiceTests(unittest.TestCase):
    def test_normal_transcript_returns_ranked_explainable_candidates(self):
        result = analyze_transcript(make_transcript())

        self.assertEqual(result["analysis"], "local_transcript_signals_v2")
        self.assertEqual(result["source_duration"], 90.0)
        self.assertGreater(result["candidate_count"], 0)
        self.assertLessEqual(result["candidate_count"], 5)
        self.assertEqual([item["rank"] for item in result["candidates"]], list(range(1, result["candidate_count"] + 1)))
        for candidate in result["candidates"]:
            self.assertEqual(set(candidate["score_components"]), {
                "expressiveness", "question_followed_by_utterance", "lexical_novelty",
                "lexical_diversity", "pace_change", "segment_density",
            })
            self.assertTrue(candidate["reasons"])
            self.assertIsInstance(candidate["transcript_excerpt"], str)

    def test_conversation_cues_raise_candidate_score_and_explain_why(self):
        result = analyze_transcript(make_transcript())
        highlighted = next(
            candidate for candidate in result["candidates"]
            if "suddenly go quiet" in candidate["transcript_excerpt"]
        )

        self.assertGreater(highlighted["score_components"]["expressiveness"], 0)
        self.assertGreater(highlighted["score_components"]["question_followed_by_utterance"], 0)
        self.assertTrue(any("question" in reason.lower() for reason in highlighted["reasons"]))

    def test_scores_are_bounded_and_candidates_are_ranked_highest_first(self):
        result = analyze_transcript(make_transcript())
        scores = [candidate["score"] for candidate in result["candidates"]]

        self.assertEqual(scores, sorted(scores, reverse=True))
        for candidate in result["candidates"]:
            self.assertGreaterEqual(candidate["score"], 0)
            self.assertLessEqual(candidate["score"], 100)
            for component in candidate["score_components"].values():
                self.assertGreaterEqual(component, 0)
                self.assertLessEqual(component, 1)

    def test_candidate_times_and_durations_stay_inside_source_and_config(self):
        duration = 104.1234567
        result = analyze_transcript(
            make_transcript(duration),
            HighlightConfig(min_duration=8, target_duration=24, max_duration=40),
        )

        for candidate in result["candidates"]:
            self.assertGreaterEqual(candidate["start"], 0)
            self.assertGreater(candidate["end"], candidate["start"])
            self.assertLessEqual(candidate["end"], duration)
            self.assertAlmostEqual(candidate["duration"], candidate["end"] - candidate["start"])
            self.assertLessEqual(candidate["duration"], 40)

    def test_segment_end_is_clamped_to_source_duration(self):
        result = analyze_transcript(make_transcript(
            duration=20,
            segments=[{"start": 16, "end": 25, "text": "A final clipped segment."}],
        ))

        self.assertEqual(result["warnings"], [
            {"code": "lexical_novelty_unavailable", "count": 1},
            {"code": "segment_clipped_to_duration", "count": 1},
        ])
        self.assertLessEqual(result["candidates"][0]["end"], 20)

    def test_empty_transcript_returns_no_candidates_and_explanation(self):
        result = analyze_transcript({"duration": 12, "segments": []})

        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["candidate_count"], 0)
        self.assertEqual(result["warnings"], [
            {"code": "empty_transcript", "count": 1},
            {"code": "lexical_novelty_unavailable", "count": 1},
            {"code": "no_valid_segments", "count": 1},
        ])

    def test_malformed_segments_are_skipped_and_reported(self):
        result = analyze_transcript({
            "duration": 30,
            "segments": [
                None,
                {"start": 4, "end": 3, "text": "Backwards."},
                {"start": 1, "end": 2, "text": "   "},
                {"start": 5, "end": 6, "text": "Valid line."},
                {"start": math.nan, "end": 8, "text": "Non-finite."},
                {"start": 8, "end": 9, "text": "x" * (MAX_SEGMENT_TEXT_CHARS + 1)},
                {"start": 9, "end": 10, "text": "\ud800"},
            ],
        })

        self.assertEqual(result["candidate_count"], 1)
        self.assertEqual(result["warnings"], [
            {"code": "empty_segment", "count": 1},
            {"code": "invalid_segment", "count": 3},
            {"code": "invalid_segment_time", "count": 1},
            {"code": "lexical_novelty_unavailable", "count": 1},
            {"code": "segment_text_too_long", "count": 1},
        ])

    def test_invalid_transcript_envelopes_and_sizes_are_rejected(self):
        invalid_inputs = (
            None,
            {"duration": 0, "segments": []},
            {"duration": math.nan, "segments": []},
            {"duration": 10**1000, "segments": []},
            {"duration": 10, "segments": None},
            {"duration": 10, "segments": [None] * (MAX_TRANSCRIPT_SEGMENTS + 1)},
            {"duration": 10, "segments": [{"text": "x" * (MAX_TRANSCRIPT_TEXT_CHARS + 1)}]},
        )
        for transcript in invalid_inputs:
            with self.subTest(transcript_type=type(transcript).__name__):
                with self.assertRaises(TranscriptValidationError):
                    analyze_transcript(transcript)

    def test_short_recording_uses_the_available_duration(self):
        result = analyze_transcript({
            "duration": 5.5,
            "segments": [{"start": 0.8, "end": 4.0, "text": "A short recording."}],
        })

        self.assertEqual(result["candidate_count"], 1)
        self.assertEqual(result["candidates"][0]["start"], 0)
        self.assertEqual(result["candidates"][0]["end"], 5.5)
        self.assertLess(result["candidates"][0]["duration"], HighlightConfig().min_duration)

    def test_transcript_excerpt_is_bounded(self):
        result = analyze_transcript({
            "duration": 20,
            "segments": [
                {"start": 0, "end": 8, "text": "a " * 1_500},
                {"start": 9, "end": 18, "text": "b " * 1_500},
            ],
        })

        excerpt = result["candidates"][0]["transcript_excerpt"]
        self.assertLessEqual(len(excerpt), 1_200)
        self.assertTrue(excerpt.endswith("..."))

    def test_duplicate_and_overlapping_segments_are_merged_safely(self):
        result = analyze_transcript({
            "duration": 12,
            "segments": [
                {"start": 1, "end": 5, "text": "One thought begins."},
                {"start": 1, "end": 5, "text": "One thought begins."},
                {"start": 4, "end": 8, "text": "A connected thought follows."},
            ],
        })

        self.assertEqual(result["candidate_count"], 1)
        warning_counts = {warning["code"]: warning["count"] for warning in result["warnings"]}
        self.assertEqual(warning_counts["duplicate_segment"], 1)
        self.assertEqual(warning_counts["overlapping_segments_merged"], 1)
        self.assertIn("connected thought", result["candidates"][0]["transcript_excerpt"])

    def test_excessively_overlapping_candidate_windows_are_suppressed(self):
        segments = [
            {"start": float(start), "end": float(start + 3), "text": f"Turn number {start}."}
            for start in range(0, 115, 5)
        ]
        result = analyze_transcript(
            {"duration": 120, "segments": segments},
            HighlightConfig(max_candidates=10),
        )
        candidates = result["candidates"]

        for index, left in enumerate(candidates):
            for right in candidates[index + 1:]:
                overlap = max(0, min(left["end"], right["end"]) - max(left["start"], right["start"]))
                ratio = overlap / min(left["duration"], right["duration"])
                self.assertLessEqual(ratio, 0.55)

    def test_different_language_and_transcript_patterns_are_supported(self):
        transcripts = [
            {"duration": 45, "segments": [
                {"start": 1, "end": 5, "text": "¿Qué cambió cuando llegó la respuesta?"},
                {"start": 5.5, "end": 10, "text": "La situación tomó un rumbo inesperado."},
            ]},
            {"duration": 45, "segments": [
                {"start": 1, "end": 5, "text": "今日は静かな話から始めます。"},
                {"start": 7, "end": 11, "text": "次の場面では全く違う結果になりました。"},
            ]},
            {"duration": 45, "segments": [
                {"start": 1, "end": 5, "text": "We begin with a plain statement."},
                {"start": 7, "end": 11, "text": "Another plain statement follows."},
            ]},
        ]

        results = [analyze_transcript(transcript) for transcript in transcripts]
        self.assertTrue(all(result["candidate_count"] for result in results))
        self.assertTrue(all(result["candidates"][0]["reasons"] for result in results))

    def test_results_are_deterministic_for_identical_input(self):
        transcript = make_transcript()

        self.assertEqual(analyze_transcript(transcript), analyze_transcript(transcript))

    def test_out_of_order_segments_are_normalized_deterministically(self):
        transcript = make_transcript()
        transcript["segments"] = list(reversed(transcript["segments"]))
        ordered = make_transcript()
        self.assertEqual(analyze_transcript(transcript), analyze_transcript(ordered))

    def test_negative_segment_start_is_skipped(self):
        result = analyze_transcript({"duration": 20, "segments": [
            {"start": -0.1, "end": 1, "text": "Invalid start."},
            {"start": 2, "end": 4, "text": "Valid segment."},
        ]})
        self.assertEqual(result["warnings"], [
            {"code": "invalid_segment_time", "count": 1},
            {"code": "lexical_novelty_unavailable", "count": 1},
        ])

    def test_novelty_is_unavailable_for_short_transcripts(self):
        result = analyze_transcript({"duration": 30, "segments": [
            {"start": 1, "end": 3, "text": "Uncommon zephyr."},
            {"start": 4, "end": 6, "text": "Uncommon quasar."},
        ]})
        self.assertIn("lexical_novelty", result["scoring"]["unavailable_components"])
        self.assertEqual(result["candidates"][0]["score_components"]["lexical_novelty"], 0)
        self.assertFalse(any("uncommon words" in reason.lower() for reason in result["candidates"][0]["reasons"]))

    def test_repetitive_large_transcript_does_not_look_novel(self):
        segments = [
            {"start": i * 3, "end": i * 3 + 2, "text": "repeat phrase repeat phrase repeat phrase"}
            for i in range(8)
        ]
        candidate = analyze_transcript({"duration": 30, "segments": segments})["candidates"][0]
        self.assertEqual(candidate["score_components"]["lexical_novelty"], 0)

    def test_larger_transcript_can_expose_lexical_novelty(self):
        segments = [
            {"start": i * 4, "end": i * 4 + 3, "text": text}
            for i, text in enumerate([
                "common phrase common phrase common phrase",
                "common phrase common phrase common phrase",
                "common phrase common phrase common phrase",
                "common phrase common phrase common phrase",
                "common phrase common phrase common phrase",
                "common phrase common phrase common phrase",
                "zephyr quasar nebula uncommon",
                "common phrase common phrase common phrase",
            ])
        ]
        result = analyze_transcript({"duration": 40, "segments": segments})
        self.assertNotIn("lexical_novelty", result["scoring"]["unavailable_components"])
        self.assertGreater(max(c["score_components"]["lexical_novelty"] for c in result["candidates"]), 0)

    def test_scoring_metadata_reproduces_returned_scores(self):
        result = analyze_transcript(make_transcript())
        scoring = result["scoring"]
        self.assertEqual(scoring["weights"], SCORING_WEIGHTS)
        self.assertAlmostEqual(sum(scoring["weights"].values()), 1.0)
        for candidate in result["candidates"]:
            expected = round(sum(
                candidate["score_components"][key] * scoring["weights"][key]
                for key in scoring["weights"]
            ) * scoring["score_scale"], scoring["score_rounding_decimals"])
            self.assertEqual(candidate["score"], expected)

    def test_fullwidth_punctuation_and_unspaced_cjk_affect_observable_components(self):
        segments = [
            {"start": i * 3, "end": i * 3 + 2, "text": text}
            for i, text in enumerate([
                "これは本当ですか？", "驚きました！", "今日は静かな話です。",
                "次の場面も続きます。", "別の例を説明します。", "ここで終わります。",
            ])
        ]
        result = analyze_transcript({"duration": 25, "segments": segments})
        components = [candidate["score_components"] for candidate in result["candidates"]]
        self.assertTrue(any(item["expressiveness"] > 0 for item in components))
        self.assertTrue(any(item["question_followed_by_utterance"] > 0 for item in components))
        self.assertTrue(any(item["lexical_diversity"] > 0 for item in components))

    def test_config_rejects_inconsistent_or_unsafe_values(self):
        for kwargs in (
            {"min_duration": 20, "target_duration": 10},
            {"target_duration": 91, "max_duration": 91},
            {"max_candidates": 0},
            {"max_overlap_ratio": 1},
            {"max_duration": math.inf},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(TranscriptValidationError):
                    HighlightConfig(**kwargs)


class HighlightRouteTests(unittest.TestCase):
    def test_asgi_route_analyzes_existing_transcription_shape(self):
        body = make_transcript(duration=50, segments=[
            {"start": 2, "end": 6, "text": "What happened after the first attempt?"},
            {"start": 6.5, "end": 11, "text": "We found a completely different answer."},
        ])
        with patch("app.main.check_media_tools", return_value={"ffmpeg": "test", "ffprobe": "test"}):
            with TestClient(main.app) as client:
                response = client.post("/video/highlights", json=body)

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["source_duration"], 50)
        self.assertGreater(payload["candidate_count"], 0)

    def test_asgi_route_validates_limits_and_duration_settings(self):
        body = make_transcript(duration=50, segments=[])
        with patch("app.main.check_media_tools", return_value={"ffmpeg": "test", "ffprobe": "test"}):
            with TestClient(main.app) as client:
                invalid_duration = client.post(
                    "/video/highlights", json={**body, "duration": 0}
                )
                invalid_config = client.post(
                    "/video/highlights",
                    json={**body, "min_clip_duration": 40, "target_clip_duration": 20},
                )
                boolean_duration = client.post(
                    "/video/highlights", json={**body, "duration": True}
                )
                boolean_candidate_count = client.post(
                    "/video/highlights", json={**body, "max_candidates": True}
                )
                missing_duration = client.post(
                    "/video/highlights", json={"segments": []}
                )

        self.assertEqual(invalid_duration.status_code, 422)
        self.assertEqual(invalid_config.status_code, 422)
        self.assertEqual(boolean_duration.status_code, 422)
        self.assertEqual(boolean_candidate_count.status_code, 422)
        self.assertEqual(missing_duration.status_code, 422)

    def _send_raw_asgi(self, chunks, content_length=None, path="/video/highlights"):
        messages = []
        receive_count = 0
        headers = [(b"content-type", b"application/json")]
        if content_length is not None:
            headers.append((b"content-length", str(content_length).encode("ascii")))

        async def receive():
            nonlocal receive_count
            receive_count += 1
            if not chunks:
                return {"type": "http.request", "body": b"", "more_body": False}
            body = chunks.pop(0)
            return {"type": "http.request", "body": body, "more_body": bool(chunks)}

        async def send(message):
            messages.append(message)

        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": "POST", "scheme": "http", "path": path,
            "raw_path": path.encode("ascii"), "query_string": b"",
            "headers": headers, "server": ("test", 80), "client": ("test", 1234),
        }
        asyncio.run(main.app(scope, receive, send))
        return messages, receive_count

    def test_oversized_declared_body_is_rejected_before_receiving_or_parsing(self):
        from app.request_body_limits import MAX_HIGHLIGHT_REQUEST_BODY_BYTES
        messages, received = self._send_raw_asgi([], MAX_HIGHLIGHT_REQUEST_BODY_BYTES + 1)
        self.assertEqual(messages[0]["status"], 413)
        self.assertEqual(received, 0)

    def test_small_json_routes_have_a_separate_one_mib_body_limit(self):
        from app.request_body_limits import MAX_SMALL_API_REQUEST_BODY_BYTES
        for path in ("/video/transcribe", "/video/clip", "/jobs/clips"):
            with self.subTest(path=path):
                messages, received = self._send_raw_asgi(
                    [], MAX_SMALL_API_REQUEST_BODY_BYTES + 1, path=path,
                )
                self.assertEqual(messages[0]["status"], 413)
                self.assertEqual(received, 0)

    def test_chunked_oversized_body_without_content_length_is_rejected(self):
        from app.request_body_limits import MAX_HIGHLIGHT_REQUEST_BODY_BYTES
        chunk = b"x" * (4 * 1024 * 1024)
        chunks = [chunk] * 8 + [b"x"]
        messages, received = self._send_raw_asgi(chunks)
        self.assertEqual(messages[0]["status"], 413)
        self.assertGreater(received, 1)
        self.assertLessEqual(received, 9)

    def test_valid_chunked_body_without_content_length_is_accepted(self):
        body = json.dumps({"duration": 20, "segments": []}).encode("utf-8")
        chunks = [body[index:index + 7] for index in range(0, len(body), 7)]
        messages, _ = self._send_raw_asgi(chunks)
        self.assertEqual(messages[0]["status"], 200)

    def test_concurrent_highlight_request_gets_bounded_busy_response(self):
        body = json.dumps({"duration": 20, "segments": []}).encode("utf-8")
        with main.highlight_analysis_limiter.try_acquire() as acquired:
            self.assertTrue(acquired)
            messages, received = self._send_raw_asgi([body])
        self.assertEqual(messages[0]["status"], 429)
        self.assertEqual(received, 0)


if __name__ == "__main__":
    unittest.main()
