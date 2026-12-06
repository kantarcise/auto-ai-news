"""Offline unit tests for scripts/daily_insights.py."""

from __future__ import annotations

import copy
import http.client
import json
import os
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from scripts.briefing_schema import load_briefing
from scripts.daily_insights import (
    INSIGHTS_MODEL,
    MAX_BULLET_CHARS,
    MAX_RESPONSE_BYTES,
    REQUEST_TIMEOUT,
    build_insights_input,
    extract_measurements,
    generate_insights,
    render_insights_markdown,
    request_insights,
    validate_insights,
)

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "sample_briefing.json"


class _FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            return self._body
        return self._body[:size]

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class _FakeOpener:
    def __init__(self, body: bytes) -> None:
        self._body = body
        self.last_request = None
        self.last_timeout = None

    def open(self, request, timeout=None) -> _FakeResponse:
        self.last_request = request
        self.last_timeout = timeout
        return _FakeResponse(self._body)


class DailyInsightsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.briefing = load_briefing(FIXTURE_PATH)

    def test_build_insights_input_excludes_urls_and_raw_bodies(self) -> None:
        payload = build_insights_input(self.briefing)
        self.assertEqual(payload["report_date"], "2026-12-04")
        self.assertEqual(len(payload["stories"]), 15)

        story4 = payload["stories"][3]
        self.assertEqual(
            set(story4.keys()),
            {"rank", "title", "publisher", "pillar", "article_type", "detail"},
        )
        self.assertEqual(story4["rank"], 4)
        self.assertEqual(story4["publisher"], "MiniMax")
        self.assertEqual(story4["pillar"], "frontier_lab")
        self.assertEqual(story4["article_type"], "research or model release")
        self.assertIn("2.74T", story4["detail"])

        for entry in payload["stories"]:
            self.assertNotIn("url", entry)
            self.assertNotIn("canonical_url", entry)
            self.assertNotIn("evidence_stats", entry)
            self.assertNotIn("article_evidence", entry)

    def test_valid_digest_with_sample_briefing_and_markdown_rendering(self) -> None:
        captured: list[str] = []
        valid_bullets = [
            "Open-weight releases span health and 3D vision with MedGemma 2 [#2] and Molmo 3 [#3].",
            "MiniMax M4 pairs 2.74T total and 66B active parameters with a 1M context window [#4].",
            "JuiceFS P2P cache warmup across 10 nodes on a 100 GiB dataset ran 4.7x faster and cut object storage reads by 85% [#7].",
        ]

        def fake_request(payload_json: str) -> str:
            captured.append(payload_json)
            return json.dumps(valid_bullets)

        bullets, status = generate_insights(self.briefing, request_fn=fake_request)
        self.assertEqual(len(captured), 1)
        self.assertEqual(bullets, valid_bullets)
        self.assertEqual(status, {"status": "ok", "count": 3, "model": INSIGHTS_MODEL})

        rendered = render_insights_markdown(bullets, self.briefing)
        self.assertTrue(rendered.startswith("## Today's Key Shifts\n\n- "))
        self.assertIn(
            "[\\#2](https://research.google/blog/introducing-medgemma-2-our-most-capable-open-model-for-health-ai-developers/)",
            rendered,
        )
        self.assertIn("[\\#3](https://allenai.org/blog/molmo3)", rendered)
        self.assertIn("[\\#4](https://www.minimax.io/blog/m4)", rendered)
        self.assertIn("[\\#7](https://d2.naver.com/helloworld/9583491)", rendered)
        self.assertTrue(rendered.endswith("\n"))

    def test_accepts_fenced_json_object_and_comma_normalized_numbers(self) -> None:
        fenced = (
            "```json\n"
            + json.dumps(
                {
                    "bullets": [
                        "Olmo RLVR analysis trained copies on 8800 documents and 19.8M tokens [#10].",
                        "Qwen4-35B-A3B and MAI-Transcribe-2.5 rolled out on Vercel AI Gateway [#12][#14].",
                    ]
                }
            )
            + "\n```"
        )
        bullets, status = generate_insights(self.briefing, request_fn=lambda _: fenced)
        self.assertIsNotNone(bullets)
        self.assertEqual(len(bullets), 2)
        self.assertEqual(status["status"], "ok")

    def test_rejects_hallucinated_numbers_and_mismatched_units(self) -> None:
        cases = [
            # Hallucinated benchmark percentage
            [
                "MiniMax M4 reaches 92.4% on GPQA with 2.74T parameters [#4].",
                "MedGemma 2 targets health AI developers [#2].",
            ],
            # Wrong scale unit (2.74B instead of 2.74T)
            [
                "MiniMax M4 features 2.74B total parameters [#4].",
                "MedGemma 2 targets health AI developers [#2].",
            ],
            # Wrong storage unit (100GB instead of 100GiB)
            [
                "JuiceFS P2P warms a 100GB dataset across 10 nodes [#7].",
                "MedGemma 2 targets health AI developers [#2].",
            ],
            # Unit added to unitless count (10% instead of 10 nodes)
            [
                "JuiceFS P2P improves throughput by 10% across nodes [#7].",
                "MedGemma 2 targets health AI developers [#2].",
            ],
            # Metric from story #7 cited only under story #4
            [
                "MiniMax M4 reduces object storage reads by 85% [#4].",
                "MedGemma 2 targets health AI developers [#2].",
            ],
            # Version number "MedGemma 2" must not ground a fabricated usage metric
            [
                "MedGemma processes 2 million requests [#2].",
                "Molmo 3 brings 3D understanding to vision-language models [#3].",
            ],
            # Bare version number must not ground fabricated counts or time units
            [
                "MedGemma serves 2 users [#2].",
                "Molmo 3 brings 3D understanding to vision-language models [#3].",
            ],
            [
                "MedGemma uses 2 tokens [#2].",
                "Molmo 3 brings 3D understanding to vision-language models [#3].",
            ],
            [
                "MedGemma took 2 days [#2].",
                "Molmo 3 brings 3D understanding to vision-language models [#3].",
            ],
            [
                "MedGemma 2 handles 2% more queries [#2].",
                "Molmo 3 brings 3D understanding to vision-language models [#3].",
            ],
            # Matching scale ("1M" / "1 million") but fabricated measured quantity
            [
                "MiniMax M4 handles 1 million requests [#4].",
                "MedGemma 2 targets health AI developers [#2].",
            ],
            # Matching bare count ("8800" / "10") but wrong measured quantity
            [
                "Olmo RLVR trained on 8800 tokens [#10].",
                "MedGemma 2 targets health AI developers [#2].",
            ],
            [
                "JuiceFS P2P warms 10 datasets [#7].",
                "MedGemma 2 targets health AI developers [#2].",
            ],
            # Matching scale ("19.8M" / "19.8 million") but wrong measured quantity
            [
                "Olmo RLVR served 19.8 million users [#10].",
                "MedGemma 2 targets health AI developers [#2].",
            ],
        ]
        for candidate in cases:
            with self.subTest(candidate=candidate):
                self.assertIsNone(validate_insights(self.briefing, candidate))
                bullets, status = generate_insights(
                    self.briefing,
                    request_fn=lambda _, payload=candidate: json.dumps(payload),
                )
                self.assertIsNone(bullets)
                self.assertEqual(status["reason"], "validation_failed")

    def test_rejects_invalid_or_missing_rank_citations(self) -> None:
        cases = [
            # Out-of-range rank
            [
                "Open-weight models expand across labs [#99].",
                "MedGemma 2 targets health AI developers [#2].",
            ],
            # Zero rank
            [
                "Open-weight models expand across labs [#0].",
                "MedGemma 2 targets health AI developers [#2].",
            ],
            # Leading zero rank
            [
                "Open-weight models expand across labs [#02].",
                "MedGemma 2 targets health AI developers [#2].",
            ],
            # Negative rank
            [
                "Open-weight models expand across labs [#-1].",
                "MedGemma 2 targets health AI developers [#2].",
            ],
            # Missing citation
            [
                "Open-weight models expand across labs.",
                "MedGemma 2 targets health AI developers [#2].",
            ],
            # Citation only, no prose
            [
                "[#1]",
                "MedGemma 2 targets health AI developers [#2].",
            ],
        ]
        for candidate in cases:
            with self.subTest(candidate=candidate):
                self.assertIsNone(validate_insights(self.briefing, candidate))

    def test_rejects_oversized_empty_nonprintable_and_wrong_count(self) -> None:
        long_bullet = ("A" * (MAX_BULLET_CHARS - 3)) + " [#1]"
        self.assertGreater(len(long_bullet), MAX_BULLET_CHARS)
        cases = [
            [],
            ["Only one bullet [#1]."],
            [f"Bullet {ch} covers AI tooling [#1]." for ch in "ABCDEF"],
            [long_bullet, "MedGemma 2 targets health AI developers [#2]."],
            [
                "Line one\nLine two [#1].",
                "MedGemma 2 targets health AI developers [#2].",
            ],
            [
                "Tab\tcharacter [#1].",
                "MedGemma 2 targets health AI developers [#2].",
            ],
        ]
        for candidate in cases:
            with self.subTest(candidate=candidate):
                self.assertIsNone(validate_insights(self.briefing, candidate))

    def test_skips_quiet_day_under_three_stories(self) -> None:
        called = False

        def should_not_run(_: str) -> str:
            nonlocal called
            called = True
            return "[]"

        for count in (0, 1, 2):
            quiet = copy.deepcopy(self.briefing)
            quiet["stories"] = quiet["stories"][:count]
            bullets, status = generate_insights(quiet, request_fn=should_not_run)
            self.assertIsNone(bullets)
            self.assertEqual(status["status"], "skipped")
            self.assertEqual(status["reason"], "too_few_stories")
        self.assertFalse(called)

    def test_skips_rules_and_rules_fallback_selection(self) -> None:
        called = False

        def should_not_run(_: str) -> str:
            nonlocal called
            called = True
            return "[]"

        for mode in ("rules", "rules-fallback"):
            fallback = copy.deepcopy(self.briefing)
            fallback["selection"] = mode
            fallback["model"] = None
            fallback["policy"] = None
            bullets, status = generate_insights(fallback, request_fn=should_not_run)
            self.assertIsNone(bullets)
            self.assertEqual(status["status"], "skipped")
            self.assertEqual(status["reason"], "not_model_assisted")
        self.assertFalse(called)

    def test_silent_omit_on_provider_error_and_malformed_json(self) -> None:
        for exc in (
            TimeoutError("timed out"),
            urllib.error.URLError("dns failure"),
            http.client.RemoteDisconnected("closed"),
            ValueError("bad envelope"),
        ):
            with self.subTest(exc=type(exc).__name__):

                def failing(_: str, err=exc) -> str:
                    raise err

                bullets, status = generate_insights(self.briefing, request_fn=failing)
                self.assertIsNone(bullets)
                self.assertEqual(status["status"], "error")
                self.assertEqual(status["reason"], "provider_error")

        for bad_response in (None, "", "not json", '{"wrong": 1}', "123"):
            with self.subTest(bad_response=bad_response):
                bullets, status = generate_insights(
                    self.briefing, request_fn=lambda _, r=bad_response: r
                )
                self.assertIsNone(bullets)
                self.assertEqual(status["reason"], "malformed_response")

    def test_skips_when_credentials_missing_for_default_request(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            bullets, status = generate_insights(self.briefing)
        self.assertIsNone(bullets)
        self.assertEqual(status["status"], "skipped")
        self.assertEqual(status["reason"], "missing_credentials")

    def test_request_insights_uses_gemma4_options_and_enforces_limits(self) -> None:
        response_body = json.dumps(
            {
                "success": True,
                "result": {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": '["Bullet one [#1].", "Bullet two [#2]."]'
                            },
                        }
                    ]
                },
            }
        ).encode("utf-8")
        opener = _FakeOpener(response_body)
        content = request_insights(opener, "a" * 32, "secret-token", '{"stories":[]}')
        self.assertEqual(content, '["Bullet one [#1].", "Bullet two [#2]."]')
        self.assertEqual(opener.last_timeout, REQUEST_TIMEOUT)
        self.assertIn(INSIGHTS_MODEL, opener.last_request.full_url)
        self.assertEqual(
            opener.last_request.get_header("Authorization"), "Bearer secret-token"
        )
        sent = json.loads(opener.last_request.data.decode("utf-8"))
        self.assertEqual(sent["temperature"], 0)
        self.assertEqual(sent["chat_template_kwargs"], {"enable_thinking": False})

        oversized = _FakeOpener(b"x" * (MAX_RESPONSE_BYTES + 1))
        with self.assertRaises(ValueError):
            request_insights(oversized, "a" * 32, "secret-token", "{}")

    def test_render_insights_markdown_escapes_special_chars_and_blocks_bad_urls(
        self,
    ) -> None:
        bullets = [
            "MiniMax *M4* (`2.74T`) <script>alert(1)</script> & [spoof](https://evil.example) [#4].",
            "JuiceFS P2P | 85% fewer reads [#7][#2].",
        ]
        rendered = render_insights_markdown(bullets, self.briefing)
        self.assertNotIn("<script>", rendered)
        self.assertIn("&lt;script&gt;alert\\(1\\)&lt;/script&gt;", rendered)
        self.assertIn("\\*M4\\*", rendered)
        self.assertIn("\\[spoof\\]\\(https://evil\\.example\\)", rendered)
        self.assertIn("[\\#4](https://www.minimax.io/blog/m4)", rendered)
        self.assertIn("[\\#7](https://d2.naver.com/helloworld/9583491)", rendered)
        self.assertIn(
            "[\\#2](https://research.google/blog/introducing-medgemma-2-our-most-capable-open-model-for-health-ai-developers/)",
            rendered,
        )

        # Unsafe URL must not be rendered as a clickable link
        unsafe_briefing = copy.deepcopy(self.briefing)
        unsafe_briefing["stories"][0]["url"] = "javascript:alert(1)"
        unsafe_rendered = render_insights_markdown(["Test [#1]."], unsafe_briefing)
        self.assertNotIn("javascript:", unsafe_rendered)
        self.assertIn("\\[\\#1\\]", unsafe_rendered)

        self.assertEqual(render_insights_markdown([], self.briefing), "")
        self.assertEqual(render_insights_markdown(None, self.briefing), "")

    def test_accepts_word_scale_matching_grounded_quantity(self) -> None:
        bullets = [
            "MiniMax M4 scales to 2.74 trillion parameters and 66 billion active parameters [#4].",
            "Olmo RLVR copies trained on 19.8 million tokens across 8,800 documents [#10].",
        ]
        self.assertEqual(validate_insights(self.briefing, bullets), bullets)

    def test_extract_measurements_handles_hyphenated_names_and_units(self) -> None:
        self.assertEqual(
            extract_measurements("Qwen4-35B-A3B and Kanana-2-audio-encoder"),
            [("4", None), ("35", "B"), ("3", "B"), ("2", None)],
        )
        self.assertEqual(
            extract_measurements(
                "4.7 times faster, -15%, 100GiB, 2.74 trillion, 2 million requests, 3D"
            ),
            [
                ("4.7", "x"),
                ("-15", "%"),
                ("100", "GiB"),
                ("2.74", "T"),
                ("2", "M"),
                ("3", "D"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
