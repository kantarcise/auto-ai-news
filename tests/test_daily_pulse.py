"""Offline deterministic tests for scripts/daily_pulse.py."""

from __future__ import annotations

import copy
import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from scripts.briefing_schema import load_briefing, validate_briefing
from scripts.daily_pulse import (
    DAY_MODE_ENGINEERING_HEAVY,
    DAY_MODE_MAJOR_LAUNCH,
    DAY_MODE_QUIET,
    DAY_MODE_STEADY,
    compute_pulse,
    main,
    render_pulse_markdown,
)

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "sample_briefing.json"


def _make_story(
    rank: int,
    *,
    title: str | None = None,
    publisher: str | None = None,
    category: str = "commentary",
    read_minutes: int | None = None,
    content_provenance: str | None = None,
    evidence_completeness: str = "unknown",
    evidence_truncated: bool = False,
    article_type: str = "opinion or discussion",
    engineering_detail: str = "no",
    include_answers: bool = True,
) -> dict[str, Any]:
    url = f"https://example.com/story-{rank}"
    story_title = title or f"AI industry commentary piece {rank}"
    pub = publisher or f"Publisher {rank}"
    provenance = (
        content_provenance
        if content_provenance is not None
        else ("atom_content" if read_minutes is not None else "summary")
    )
    return {
        "id": 1000 + rank,
        "rank": rank,
        "title": story_title,
        "url": url,
        "canonical_url": url,
        "source": pub,
        "publisher": pub,
        "category": category,
        "published": "2026-12-04T08:00:00+00:00",
        "rank_score": round(4.0 - rank * 0.1, 2),
        "stars": 3,
        "word_count": (read_minutes * 225) if read_minutes is not None else 0,
        "read_minutes": read_minutes,
        "content_provenance": provenance,
        "evidence_stats": {
            "word_count": 500,
            "provenance": "article_body",
            "completeness": evidence_completeness,
            "truncated": evidence_truncated,
        },
        "answers": (
            {
                "ai_subject": "yes",
                "engineering_detail": engineering_detail,
                "article_type": article_type,
            }
            if include_answers
            else None
        ),
        "alternate_coverage": [],
        "clairic_detail": None,
        "title_gloss": None,
    }


def _make_briefing(
    stories: list[dict[str, Any]],
    *,
    selection: str = "model-assisted",
) -> dict[str, Any]:
    is_model = selection == "model-assisted"
    payload = {
        "schema_version": 1,
        "generated_at": "2026-12-04T14:47:00+00:00",
        "report_date": "2026-12-04",
        "lookback_hours": 72,
        "selection": selection,
        "model": "@cf/cloudflare/clef" if is_model else None,
        "policy": "content-shadow-v1" if is_model else None,
        "history_enabled": True,
        "stories": stories,
        "catch_up": [],
        "previous_report_dates": ["2026-12-03"],
        "legacy_release_count": 0,
        "diagnostics": [],
        "receipt_urls": sorted(story["canonical_url"] for story in stories),
    }
    return validate_briefing(payload)


class DailyPulseTest(unittest.TestCase):
    def test_sample_briefing_fixture(self) -> None:
        briefing = load_briefing(FIXTURE_PATH)
        pulse = compute_pulse(briefing)

        self.assertEqual(pulse["report_date"], "2026-12-04")
        self.assertEqual(pulse["selection"], "model-assisted")
        self.assertEqual(pulse["signal_basis"], "model-assisted")
        self.assertEqual(pulse["day_mode"], DAY_MODE_MAJOR_LAUNCH)
        self.assertEqual(pulse["total_stories"], 15)
        self.assertEqual(pulse["unique_publishers"], 12)
        self.assertEqual(pulse["catch_up_count"], 2)
        self.assertEqual(
            pulse["pillars"],
            {"releases": 5, "engineering": 5, "analysis_other": 5},
        )
        self.assertEqual(
            sum(pulse["pillars"].values()),
            pulse["total_stories"],
        )
        self.assertEqual(pulse["signals"]["release_count"], 5)
        self.assertEqual(pulse["signals"]["frontier_lab_release_count"], 2)
        self.assertEqual(pulse["signals"]["engineering_count"], 9)
        self.assertEqual(pulse["signals"]["engineering_share"], 0.6)
        self.assertEqual(
            pulse["top_reading_time"],
            {
                "considered_stories": 5,
                "known_count": 0,
                "unknown_count": 5,
                "partial_body_count": 0,
                "is_lower_bound": False,
                "total_minutes": None,
                "status": "unknown",
            },
        )

        md = render_pulse_markdown(pulse)
        self.assertIn("## Daily AI Pulse — Major Launch Day", md)
        self.assertIn(
            "5 research or model releases (including 2 from frontier labs)", md
        )
        self.assertIn("15 new stories from 12 publishers", md)
        self.assertIn("5 releases · 5 engineering · 5 analysis/other", md)
        self.assertIn("Unknown (0 of top 5 have feed reading time)", md)
        self.assertIn("not editorial quality grades", md)
        self.assertIn(
            "Major Launch Day → Engineering-Heavy Day → Quiet Day → Steady Briefing", md
        )

    def test_major_launch_day_from_three_non_frontier_releases(self) -> None:
        stories = [
            _make_story(
                i,
                category="research",
                article_type="research or model release",
                engineering_detail="no",
            )
            for i in range(1, 4)
        ] + [_make_story(i) for i in range(4, 10)]
        pulse = compute_pulse(_make_briefing(stories))

        self.assertEqual(pulse["day_mode"], DAY_MODE_MAJOR_LAUNCH)
        self.assertEqual(pulse["signals"]["release_count"], 3)
        self.assertEqual(pulse["signals"]["frontier_lab_release_count"], 0)

    def test_major_launch_day_focused_two_frontier_lab_releases(self) -> None:
        stories = [
            _make_story(
                1,
                category="frontier_lab",
                article_type="research or model release",
                read_minutes=6,
            ),
            _make_story(
                2,
                category="frontier_lab",
                article_type="research or model release",
                read_minutes=8,
            ),
            _make_story(3, category="commentary", read_minutes=4),
        ]
        pulse = compute_pulse(_make_briefing(stories))

        self.assertEqual(pulse["day_mode"], DAY_MODE_MAJOR_LAUNCH)
        self.assertEqual(pulse["total_stories"], 3)
        self.assertEqual(pulse["signals"]["frontier_lab_release_count"], 2)
        self.assertEqual(pulse["top_reading_time"]["status"], "complete")
        self.assertEqual(pulse["top_reading_time"]["total_minutes"], 18)
        md = render_pulse_markdown(pulse)
        self.assertIn("~18 min (top 3 stories)", md)

    def test_non_release_frontier_lab_posts_do_not_trigger_major_launch(self) -> None:
        stories = [
            _make_story(
                i,
                category="frontier_lab",
                article_type="opinion or discussion",
                engineering_detail="no",
            )
            for i in range(1, 9)
        ]
        pulse = compute_pulse(_make_briefing(stories))

        self.assertEqual(pulse["day_mode"], DAY_MODE_STEADY)
        self.assertEqual(pulse["signals"]["frontier_lab_release_count"], 0)

    def test_engineering_heavy_day_boundary_and_min_story_guard(self) -> None:
        # Exactly 2/5 (40%) with >= 5 total stories -> Engineering-Heavy Day
        five_stories = [
            _make_story(
                1, article_type="technical explanation", engineering_detail="no"
            ),
            _make_story(
                2, article_type="opinion or discussion", engineering_detail="yes"
            ),
            _make_story(3),
            _make_story(4),
            _make_story(5),
        ]
        pulse_five = compute_pulse(_make_briefing(five_stories))
        self.assertEqual(pulse_five["day_mode"], DAY_MODE_ENGINEERING_HEAVY)
        self.assertEqual(pulse_five["signals"]["engineering_count"], 2)
        self.assertEqual(pulse_five["signals"]["engineering_share"], 0.4)

        # 2/4 (50%) has < 5 total stories -> falls through to Quiet Day
        four_stories = five_stories[:4]
        pulse_four = compute_pulse(_make_briefing(four_stories))
        self.assertEqual(pulse_four["day_mode"], DAY_MODE_QUIET)

    def test_quiet_day_low_volume_and_empty_briefing(self) -> None:
        # 0-story empty briefing
        empty_pulse = compute_pulse(_make_briefing([]))
        self.assertEqual(empty_pulse["day_mode"], DAY_MODE_QUIET)
        self.assertEqual(empty_pulse["total_stories"], 0)
        self.assertEqual(empty_pulse["unique_publishers"], 0)
        self.assertEqual(
            empty_pulse["pillars"],
            {"releases": 0, "engineering": 0, "analysis_other": 0},
        )
        self.assertEqual(empty_pulse["signals"]["engineering_share"], 0.0)
        self.assertEqual(empty_pulse["top_reading_time"]["status"], "empty")
        empty_md = render_pulse_markdown(empty_pulse)
        self.assertIn("## Daily AI Pulse — Quiet Day", empty_md)
        self.assertIn("0 new stories from 0 publishers", empty_md)
        self.assertIn("0 min (no new stories)", empty_md)

        # 7 non-launch, low-engineering stories -> Quiet Day
        seven_stories = [_make_story(i) for i in range(1, 8)]
        seven_pulse = compute_pulse(_make_briefing(seven_stories))
        self.assertEqual(seven_pulse["day_mode"], DAY_MODE_QUIET)
        self.assertEqual(seven_pulse["total_stories"], 7)

    def test_steady_briefing_normal_volume(self) -> None:
        # 8 stories, 1 release, 2 engineering (25% < 40%) -> Steady Briefing
        stories = [
            _make_story(
                1,
                category="research",
                article_type="research or model release",
                engineering_detail="no",
                read_minutes=5,
            ),
            _make_story(
                2,
                category="engineering",
                article_type="technical explanation",
                engineering_detail="yes",
                read_minutes=7,
            ),
            _make_story(
                3,
                category="engineering",
                article_type="technical explanation",
                engineering_detail="yes",
                read_minutes=None,
            ),
            *[_make_story(i, read_minutes=None) for i in range(4, 9)],
        ]
        pulse = compute_pulse(_make_briefing(stories))

        self.assertEqual(pulse["day_mode"], DAY_MODE_STEADY)
        self.assertEqual(
            pulse["pillars"],
            {"releases": 1, "engineering": 2, "analysis_other": 5},
        )
        self.assertEqual(
            pulse["top_reading_time"],
            {
                "considered_stories": 5,
                "known_count": 2,
                "unknown_count": 3,
                "partial_body_count": 0,
                "is_lower_bound": True,
                "total_minutes": 12,
                "status": "partial",
            },
        )
        md = render_pulse_markdown(pulse)
        self.assertIn("## Daily AI Pulse — Steady Briefing", md)
        self.assertIn(
            "~12+ min (partial: 2 of top 5 with feed reading time; 3 unknown)", md
        )

    def test_top_reading_time_all_five_present_with_one_partial_body(self) -> None:
        # Regression: all 5 estimates exist (5+7+9+10+6 = 37 min), with rank 3
        # derived from a partial body -> total must preserve the lower-bound '+'.
        stories = [
            _make_story(1, read_minutes=5, content_provenance="extracted_body"),
            _make_story(2, read_minutes=7, content_provenance="extracted_body"),
            _make_story(
                3,
                read_minutes=9,
                content_provenance="partial_body",
                evidence_completeness="partial",
                evidence_truncated=True,
            ),
            _make_story(4, read_minutes=10, content_provenance="extracted_body"),
            _make_story(5, read_minutes=6, content_provenance="extracted_body"),
        ]
        pulse = compute_pulse(_make_briefing(stories))
        self.assertEqual(
            pulse["top_reading_time"],
            {
                "considered_stories": 5,
                "known_count": 5,
                "unknown_count": 0,
                "partial_body_count": 1,
                "is_lower_bound": True,
                "total_minutes": 37,
                "status": "lower_bound",
            },
        )
        md = render_pulse_markdown(pulse)
        self.assertIn("~37+ min (top 5 stories; 1 partial body)", md)

    def test_top_reading_time_partial_evidence_on_body_vs_atom_feed(self) -> None:
        # Body-derived reading time with truncated evidence_stats marks lower bound.
        body_stories = [
            _make_story(1, read_minutes=5, content_provenance="article_body"),
            _make_story(
                2,
                read_minutes=8,
                content_provenance="article_body",
                evidence_truncated=True,
            ),
            _make_story(3, read_minutes=4, content_provenance="article_body"),
        ]
        body_pulse = compute_pulse(_make_briefing(body_stories))
        self.assertEqual(body_pulse["top_reading_time"]["status"], "lower_bound")
        self.assertEqual(body_pulse["top_reading_time"]["partial_body_count"], 1)
        self.assertTrue(body_pulse["top_reading_time"]["is_lower_bound"])
        self.assertIn(
            "~17+ min (top 3 stories; 1 partial body)",
            render_pulse_markdown(body_pulse),
        )

        # Full atom_content feed reading time is not treated as partial even if
        # model-assessment evidence_stats was truncated.
        feed_stories = [
            _make_story(
                1,
                read_minutes=15,
                content_provenance="atom_content",
                evidence_truncated=True,
            ),
            _make_story(2, read_minutes=5, content_provenance="rss_content"),
        ]
        feed_pulse = compute_pulse(_make_briefing(feed_stories))
        self.assertEqual(feed_pulse["top_reading_time"]["status"], "complete")
        self.assertEqual(feed_pulse["top_reading_time"]["partial_body_count"], 0)
        self.assertFalse(feed_pulse["top_reading_time"]["is_lower_bound"])
        self.assertIn("~20 min (top 2 stories)", render_pulse_markdown(feed_pulse))

    def test_top_reading_time_incomplete_with_partial_body(self) -> None:
        stories = [
            _make_story(1, read_minutes=5, content_provenance="extracted_body"),
            _make_story(2, read_minutes=9, content_provenance="partial_body"),
            _make_story(3, read_minutes=None),
            _make_story(4, read_minutes=None),
            _make_story(5, read_minutes=None),
        ]
        pulse = compute_pulse(_make_briefing(stories))
        self.assertEqual(pulse["top_reading_time"]["status"], "partial")
        self.assertEqual(pulse["top_reading_time"]["partial_body_count"], 1)
        self.assertTrue(pulse["top_reading_time"]["is_lower_bound"])
        self.assertIn(
            "~14+ min (partial: 2 of top 5 with feed reading time; 3 unknown; 1 partial body)",
            render_pulse_markdown(pulse),
        )

    def test_top_reading_time_ignores_ranks_after_five(self) -> None:
        stories = [_make_story(i, read_minutes=None) for i in range(1, 6)] + [
            _make_story(6, read_minutes=20),
            _make_story(7, read_minutes=15),
            _make_story(8, read_minutes=10),
        ]
        pulse = compute_pulse(_make_briefing(stories))
        self.assertEqual(pulse["top_reading_time"]["status"], "unknown")
        self.assertIsNone(pulse["top_reading_time"]["total_minutes"])

    def test_rules_fallback_degrades_cleanly_using_category_and_title_cues(
        self,
    ) -> None:
        stories = [
            _make_story(
                1,
                title="Introducing Frontier-5: our new open model",
                category="frontier_lab",
                publisher="Lab A",
                include_answers=False,
            ),
            _make_story(
                2,
                title="Announcing Nova-3 technical report",
                category="frontier_lab",
                publisher="Lab B",
                include_answers=False,
            ),
            _make_story(
                3,
                title="Model-X now available on AI Gateway",
                category="engineering",
                publisher="Gateway Co",
                include_answers=False,
            ),
            _make_story(
                4,
                title="CUDA kernel profiling for faster inference",
                category="commentary",
                publisher="Perf Blog",
                include_answers=False,
            ),
            _make_story(
                5,
                title="Reflections on AI governance in 2026",
                category="commentary",
                publisher="Policy Weekly",
                include_answers=False,
            ),
        ]
        briefing = _make_briefing(stories, selection="rules-fallback")
        pulse = compute_pulse(briefing)

        self.assertEqual(pulse["selection"], "rules-fallback")
        self.assertEqual(pulse["signal_basis"], "rules-heuristic")
        self.assertEqual(pulse["day_mode"], DAY_MODE_MAJOR_LAUNCH)
        # Gateway "now available on" changelog must not be counted as a release.
        self.assertEqual(pulse["signals"]["release_count"], 2)
        self.assertEqual(pulse["signals"]["frontier_lab_release_count"], 2)
        # Story 3 (engineering category) + Story 4 (engineering title cue) = 2
        self.assertEqual(pulse["signals"]["engineering_count"], 2)
        self.assertEqual(
            pulse["pillars"],
            {"releases": 2, "engineering": 2, "analysis_other": 1},
        )
        md = render_pulse_markdown(pulse)
        self.assertIn("source categories and title cues (rules-fallback mode;", md)

    def test_sample_briefing_degraded_to_rules_only(self) -> None:
        raw = copy.deepcopy(load_briefing(FIXTURE_PATH))
        raw["selection"] = "rules"
        raw["model"] = None
        raw["policy"] = None
        for story in raw["stories"]:
            story["answers"] = None
        pulse = compute_pulse(raw)

        self.assertEqual(pulse["selection"], "rules")
        self.assertEqual(pulse["signal_basis"], "rules-heuristic")
        self.assertEqual(
            sum(pulse["pillars"].values()),
            pulse["total_stories"],
        )
        self.assertEqual(pulse["day_mode"], DAY_MODE_MAJOR_LAUNCH)

    def test_unique_publisher_count_is_case_insensitive(self) -> None:
        stories = [
            _make_story(1, publisher="OpenAI"),
            _make_story(2, publisher="openai "),
            _make_story(3, publisher="Anthropic"),
        ]
        pulse = compute_pulse(_make_briefing(stories))
        self.assertEqual(pulse["unique_publishers"], 2)

    def test_markdown_escapes_untrusted_text(self) -> None:
        pulse = {
            "report_date": "2026-12-04",
            "selection": "rules<script>",
            "signal_basis": "rules-heuristic",
            "day_mode": "Major [Launch](https://evil.test)\nDay",
            "day_mode_reason": "3 *releases* & `code` | <img src=x>",
            "total_stories": 3,
            "unique_publishers": 2,
            "catch_up_count": 0,
            "pillars": {"releases": 3, "engineering": 0, "analysis_other": 0},
            "signals": {
                "release_count": 3,
                "frontier_lab_release_count": 0,
                "engineering_count": 0,
                "engineering_share": 0.0,
            },
            "top_reading_time": {
                "considered_stories": 3,
                "known_count": 0,
                "unknown_count": 3,
                "total_minutes": None,
                "status": "unknown",
            },
        }
        md = render_pulse_markdown(pulse)
        self.assertNotIn("<script>", md)
        self.assertNotIn("<img", md)
        self.assertIn("&lt;script&gt;", md)
        self.assertIn("&lt;img src=x&gt;", md)
        self.assertIn(r"\[Launch\]", md)
        self.assertIn(r"\*releases\*", md)
        self.assertIn(r"\`code\`", md)

    def test_cli_outputs_markdown_and_json(self) -> None:
        md_buf = io.StringIO()
        with redirect_stdout(md_buf):
            code = main([str(FIXTURE_PATH)])
        self.assertEqual(code, 0)
        self.assertIn("## Daily AI Pulse — Major Launch Day", md_buf.getvalue())

        json_buf = io.StringIO()
        with redirect_stdout(json_buf):
            code = main([str(FIXTURE_PATH), "--json"])
        self.assertEqual(code, 0)
        parsed = json.loads(json_buf.getvalue())
        self.assertEqual(parsed["day_mode"], DAY_MODE_MAJOR_LAUNCH)


if __name__ == "__main__":
    unittest.main()
