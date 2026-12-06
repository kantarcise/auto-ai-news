"""Deterministic offline unit tests for scripts/weekly_vitals.py."""

from __future__ import annotations

import copy
import datetime as dt
import json
import unittest
from pathlib import Path
from typing import Any

from scripts.briefing_schema import load_briefing
from scripts.weekly_vitals import (
    compute_vitals,
    history_records_from_publication_history,
    render_pulse_addendum,
    render_vitals_markdown,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SAMPLE_BRIEFING_PATH = FIXTURES_DIR / "sample_briefing.json"


def _make_story(
    rank: int,
    *,
    publisher: str = "Databricks",
    category: str = "engineering",
    source: str | None = None,
) -> dict[str, Any]:
    return {
        "id": rank,
        "rank": rank,
        "title": f"Story {rank}",
        "url": f"https://example.com/story-{rank}",
        "canonical_url": f"https://example.com/story-{rank}",
        "source": source or publisher,
        "publisher": publisher,
        "category": category,
        "published": "2026-12-04T00:00:00+00:00",
        "rank_score": 3.0,
        "stars": 3,
        "word_count": 500,
        "read_minutes": 3,
        "content_provenance": "summary",
        "evidence_stats": None,
        "answers": None,
        "alternate_coverage": [],
        "clairic_detail": None,
        "title_gloss": None,
    }


def _make_briefing(
    *,
    report_date: str = "2026-12-04",
    stories: list[dict[str, Any]] | None = None,
    catch_up: list[dict[str, Any]] | None = None,
    diagnostics: list[dict[str, str]] | None = None,
    history_enabled: bool = True,
) -> dict[str, Any]:
    story_list = stories if stories is not None else [_make_story(1)]
    return {
        "schema_version": 1,
        "generated_at": f"{report_date}T14:00:00+00:00",
        "report_date": report_date,
        "lookback_hours": 72,
        "selection": "rules",
        "model": None,
        "policy": None,
        "history_enabled": history_enabled,
        "stories": story_list,
        "catch_up": catch_up if catch_up is not None else [],
        "previous_report_dates": [],
        "legacy_release_count": 0,
        "diagnostics": diagnostics if diagnostics is not None else [],
        "receipt_urls": [s["canonical_url"] for s in story_list],
    }


class WeeklyVitalsTests(unittest.TestCase):
    def test_sample_briefing_fixture_empty_history(self) -> None:
        briefing = load_briefing(SAMPLE_BRIEFING_PATH)
        vitals = compute_vitals(briefing, history_records=None)

        self.assertEqual(vitals["report_date"], "2026-12-04")
        self.assertEqual(vitals["window"]["history_status"], "empty")
        self.assertEqual(vitals["window"]["current_days_with_data"], 1)
        self.assertEqual(vitals["window"]["prior_days_with_data"], 0)
        self.assertEqual(vitals["volume"]["today_stories"], 15)
        self.assertEqual(vitals["volume"]["current_7d_avg"], 15.0)
        self.assertIsNone(vitals["volume"]["prior_7d_avg"])
        self.assertEqual(vitals["volume"]["direction"], "insufficient_history")

        labs = {entry["publisher"]: entry for entry in vitals["active_frontier_labs"]}
        self.assertEqual(
            set(labs.keys()),
            {"OpenAI", "AI2", "Black Forest Labs", "Google Research", "MiniMax"},
        )
        self.assertEqual(labs["OpenAI"]["story_count"], 2)
        self.assertEqual(labs["OpenAI"]["category"], "frontier_lab")
        self.assertEqual(labs["Google Research"]["category"], "research")

        self.assertEqual(vitals["recurring_momentum"]["catch_up_count"], 2)
        self.assertEqual(vitals["recurring_momentum"]["max_span_days"], 3)
        self.assertEqual(
            vitals["recurring_momentum"]["unique_sources"],
            ["Anthropic Research", "Google DeepMind"],
        )
        self.assertEqual(vitals["source_health"]["flagged_sources"], [])

        # Ensure JSON serializable
        json.dumps(vitals)

        md = render_vitals_markdown(vitals)
        self.assertIn("<details>", md)
        self.assertIn("7-Day AI Vitals (2026-12-04 UTC · today only)", md)
        self.assertIn("15 new stories today", md)
        self.assertIn("OpenAI (2)", md)
        self.assertIn("2 catch-up stories", md)
        self.assertIn("</details>", md)

    def test_full_14_day_history_volume_labs_and_flakiness(self) -> None:
        briefing = load_briefing(SAMPLE_BRIEFING_PATH)
        today = dt.date(2026, 12, 4)

        # Build 6 prior days in current 7-day window (story counts sum with today's 15 to 84 -> avg 12.0)
        # and 7 days in prior 7-day window (10 stories/day -> avg 10.0).
        current_counts = [11, 12, 10, 13, 11, 12]  # + 15 today = 84 / 7 = 12.0
        history: list[dict[str, Any]] = []

        for offset, count in enumerate(current_counts, start=1):
            day = (today - dt.timedelta(days=offset)).isoformat()
            diags: list[dict[str, str]] = [
                # Disabled sources from config/sources.json should never be flagged
                {
                    "source": "Substack Technology",
                    "message": "No stable public feed endpoint confirmed.",
                },
                {
                    "source": "Bending Spoons",
                    "message": "Verified publication feed is stale.",
                },
            ]
            if offset in {1, 2, 4}:
                diags.append({"source": "Flaky Lab", "message": f"HTTP 503 on {day}"})
            if offset in {1, 3}:
                diags.append(
                    {"source": "Occasional Feed", "message": "HTTP 502 Bad Gateway"}
                )
            # Non-skipped diagnostics should not trigger flakiness
            diags.append(
                {"source": "Quiet Blog", "message": "Freshness: No items in 72h"}
            )
            diags.append({"source": "Capped Blog", "message": "Selection: Cap reached"})
            diags.append({"source": "Paywall Blog", "message": "Content: HTTP 403"})

            history.append(
                {
                    "report_date": day,
                    "story_count": count,
                    "active_labs": [
                        {
                            "publisher": "Anthropic",
                            "category": "frontier_lab",
                            "count": 1,
                        }
                    ]
                    if offset in {1, 2}
                    else [],
                    "diagnostics": diags,
                }
            )

        for offset in range(7, 14):
            day = (today - dt.timedelta(days=offset)).isoformat()
            history.append(
                {
                    "report_date": day,
                    "story_count": 10,
                    "active_labs": [
                        {
                            "publisher": "Prior-Window-Only Lab",
                            "category": "frontier_lab",
                        }
                    ],
                    "diagnostics": [
                        {
                            "source": "Occasional Feed",
                            "message": "HTTP 502 in prior window",
                        }
                    ],
                }
            )

        vitals = compute_vitals(briefing, history_records=history)

        self.assertEqual(vitals["window"]["history_status"], "full")
        self.assertEqual(vitals["window"]["current_start"], "2026-11-28")
        self.assertEqual(vitals["window"]["current_end"], "2026-12-04")
        self.assertEqual(vitals["window"]["prior_start"], "2026-11-21")
        self.assertEqual(vitals["window"]["prior_end"], "2026-11-27")
        self.assertEqual(vitals["window"]["current_days_with_data"], 7)
        self.assertEqual(vitals["window"]["prior_days_with_data"], 7)

        self.assertEqual(vitals["volume"]["current_7d_total"], 84)
        self.assertEqual(vitals["volume"]["current_7d_avg"], 12.0)
        self.assertEqual(vitals["volume"]["prior_7d_total"], 70)
        self.assertEqual(vitals["volume"]["prior_7d_avg"], 10.0)
        self.assertEqual(vitals["volume"]["delta_per_day"], 2.0)
        self.assertEqual(vitals["volume"]["delta_pct"], 20.0)
        self.assertEqual(vitals["volume"]["direction"], "up")

        lab_names = [item["publisher"] for item in vitals["active_frontier_labs"]]
        self.assertIn("Anthropic", lab_names)
        self.assertIn("OpenAI", lab_names)
        self.assertNotIn("Prior-Window-Only Lab", lab_names)

        # Only Flaky Lab should be flagged (3 days in current 7d window).
        # Occasional Feed had 2 days in current 7d window (prior window days do not count).
        # Disabled sources and Freshness/Selection/Content diagnostics are excluded.
        flagged = vitals["source_health"]["flagged_sources"]
        self.assertEqual(len(flagged), 1)
        self.assertEqual(flagged[0]["source"], "Flaky Lab")
        self.assertEqual(flagged[0]["skipped_days"], 3)
        self.assertEqual(
            flagged[0]["dates"],
            ["2026-11-30", "2026-12-02", "2026-12-03"],
        )
        self.assertEqual(flagged[0]["latest_message"], "HTTP 503 on 2026-12-03")

        md = render_vitals_markdown(vitals, include_pulse_addendum=True)
        self.assertIn("7-day vitals: 12.0 stories/day (+20.0% vs. prior 7d)", md)
        self.assertIn("1 feed flagged", md)
        self.assertIn("7-Day AI Vitals (2026-11-28 to 2026-12-04 UTC)", md)
        self.assertIn("**Flaky Lab**", md)
        self.assertNotIn("Substack Technology", md)
        self.assertNotIn("Bending Spoons", md)

    def test_sparse_and_partial_history(self) -> None:
        briefing = _make_briefing(
            report_date="2026-12-04",
            stories=[_make_story(i) for i in range(1, 7)],
        )
        sparse_history = [
            {"report_date": "2026-12-03", "story_count": 4},
            {"report_date": "2026-12-02", "story_count": 5},
        ]
        vitals = compute_vitals(briefing, history_records=sparse_history)
        self.assertEqual(vitals["window"]["history_status"], "sparse")
        self.assertEqual(vitals["window"]["current_days_with_data"], 3)
        self.assertEqual(vitals["window"]["prior_days_with_data"], 0)
        self.assertEqual(vitals["volume"]["current_7d_avg"], 5.0)
        self.assertIsNone(vitals["volume"]["prior_7d_avg"])
        self.assertEqual(vitals["volume"]["direction"], "insufficient_history")

        md = render_vitals_markdown(vitals)
        self.assertIn("partial history", md)
        self.assertIn("prior 7-day baseline unavailable", md)

        # Partial history: full 7d current + 2d prior
        partial_history = (
            [
                {"report_date": f"2026-11-{d:02d}", "story_count": 6}
                for d in (28, 29, 30)
            ]
            + [{"report_date": f"2026-12-0{d}", "story_count": 6} for d in (1, 2, 3)]
            + [
                {"report_date": "2026-11-27", "story_count": 12},
                {"report_date": "2026-11-26", "story_count": 12},
            ]
        )
        partial_vitals = compute_vitals(briefing, history_records=partial_history)
        self.assertEqual(partial_vitals["window"]["history_status"], "partial")
        self.assertEqual(partial_vitals["volume"]["direction"], "down")
        self.assertEqual(partial_vitals["volume"]["delta_pct"], -50.0)

    def test_timezone_aware_utc_boundaries(self) -> None:
        briefing = _make_briefing(
            report_date="2026-12-04",
            stories=[_make_story(1), _make_story(2)],
        )
        history = [
            # 2026-11-27 20:00-05:00 == 2026-11-28 01:00+00:00 -> CURRENT 7d window!
            {"generated_at": "2026-11-27T20:00:00-05:00", "story_count": 8},
            # 2026-11-27 23:59:59Z -> PRIOR 7d window!
            {"generated_at": "2026-11-27T23:59:59Z", "story_count": 4},
            # 2026-11-21 00:00:00+00:00 -> exact start of PRIOR 7d window!
            {"generated_at": "2026-11-21T00:00:00+00:00", "story_count": 6},
            # 2026-11-20 23:59:59+00:00 -> outside 14d window (ignored)
            {"generated_at": "2026-11-20T23:59:59+00:00", "story_count": 99},
            # Same day as today -> ignored (today's briefing is authoritative)
            {"generated_at": "2026-12-04T08:00:00+00:00", "story_count": 99},
            # Future date -> ignored
            {"generated_at": "2026-12-05T00:00:00+00:00", "story_count": 99},
        ]

        vitals = compute_vitals(briefing, history_records=history)
        self.assertEqual(vitals["window"]["current_days_with_data"], 2)
        self.assertEqual(vitals["volume"]["current_7d_total"], 10)  # 2 today + 8
        self.assertEqual(vitals["window"]["prior_days_with_data"], 2)
        self.assertEqual(vitals["volume"]["prior_7d_total"], 10)  # 4 + 6
        self.assertEqual(vitals["volume"]["current_7d_avg"], 5.0)
        self.assertEqual(vitals["volume"]["prior_7d_avg"], 5.0)
        self.assertEqual(vitals["volume"]["direction"], "steady")

        # Naive timestamp must be rejected
        with self.assertRaises(ValueError):
            compute_vitals(
                briefing,
                history_records=[
                    {"generated_at": "2026-12-03T12:00:00", "story_count": 3}
                ],
            )

    def test_source_flakiness_same_day_dedup_and_allowlist(self) -> None:
        briefing = _make_briefing(
            report_date="2026-12-04",
            diagnostics=[
                {"source": "Burst Feed", "message": "Link 1 HTTP 500"},
                {"source": "Burst Feed", "message": "Link 2 HTTP 500"},
                {"source": "Burst Feed", "message": "Link 3 HTTP 500"},
                {"source": "Burst Feed", "message": "Link 4 HTTP 500"},
            ],
        )
        history = [
            {
                "report_date": "2026-12-03",
                "story_count": 5,
                "diagnostics": [{"source": "Burst Feed", "message": "HTTP 500"}],
            },
            {
                "report_date": "2026-12-02",
                "story_count": 5,
                "skipped_sources": ["Allowlisted Feed", "Unlisted Feed"],
            },
            {
                "report_date": "2026-12-01",
                "story_count": 5,
                "skipped_sources": ["Allowlisted Feed", "Unlisted Feed"],
            },
            {
                "report_date": "2026-11-30",
                "story_count": 5,
                "skipped_sources": ["Allowlisted Feed", "Unlisted Feed"],
            },
        ]

        # Burst Feed had 5 diagnostics across only 2 distinct days -> NOT flagged.
        vitals = compute_vitals(
            briefing,
            history_records=history,
            enabled_sources={"Burst Feed", "Allowlisted Feed"},
        )
        flagged = vitals["source_health"]["flagged_sources"]
        self.assertEqual([item["source"] for item in flagged], ["Allowlisted Feed"])
        self.assertEqual(flagged[0]["skipped_days"], 3)

    def test_publication_history_dict_input_marks_receipt_only_unknown(self) -> None:
        briefing = _make_briefing(
            report_date="2026-12-04",
            stories=[_make_story(1), _make_story(2), _make_story(3)],
        )
        pub_history = {
            "schema_version": 1,
            "report_date": "2026-12-04",
            "published": {
                "2026-12-03": ["https://a.example/1", "https://a.example/2"],
                "2026-12-02": ["https://a.example/3"],
                "2026-11-26": ["https://a.example/old-1", "https://a.example/old-2"],
            },
            "legacy_release_count": 10,
            "report_dates": ["2026-12-03", "2026-12-02", "2026-11-26"],
        }

        converted = history_records_from_publication_history(pub_history)
        self.assertEqual(len(converted), 3)
        self.assertTrue(all(rec["story_count"] is None for rec in converted))

        vitals = compute_vitals(briefing, history_records=pub_history)
        # Only today has a recorded story count; the 3 receipt-only days are excluded.
        self.assertEqual(vitals["window"]["current_days_with_data"], 1)
        self.assertEqual(vitals["window"]["prior_days_with_data"], 0)
        self.assertEqual(vitals["window"]["current_unknown_story_count_days"], 2)
        self.assertEqual(vitals["window"]["prior_unknown_story_count_days"], 1)
        self.assertEqual(vitals["volume"]["current_7d_total"], 3)
        self.assertEqual(vitals["volume"]["current_7d_avg"], 3.0)
        self.assertIsNone(vitals["volume"]["prior_7d_total"])
        self.assertIsNone(vitals["volume"]["prior_7d_avg"])
        self.assertEqual(vitals["volume"]["direction"], "insufficient_history")
        self.assertEqual(vitals["volume"]["unknown_story_count_days"], 3)

        md = render_vitals_markdown(vitals)
        self.assertIn("3 days with unknown story count excluded", md)

    def test_receipt_only_alternate_coverage_does_not_skew_story_count(self) -> None:
        # sample_briefing.json has 15 stories and 16 receipt_urls (Molmo has 1 alternate URL).
        briefing = load_briefing(SAMPLE_BRIEFING_PATH)
        self.assertEqual(len(briefing["stories"]), 15)
        self.assertEqual(len(briefing["receipt_urls"]), 16)

        # Scenario 1: Same report enters receipt-only publication history on a prior day.
        # Receipt-only days must be treated as unknown (None), never counted as 16 vs 15.
        receipt_only_history = {
            "schema_version": 1,
            "report_date": "2026-12-04",
            "published": {
                "2026-12-03": list(briefing["receipt_urls"]),
                "2026-11-26": list(briefing["receipt_urls"]),
            },
            "legacy_release_count": 0,
            "report_dates": ["2026-12-03", "2026-11-26"],
        }
        vitals_receipt_only = compute_vitals(
            briefing, history_records=receipt_only_history
        )
        self.assertEqual(vitals_receipt_only["volume"]["today_stories"], 15)
        self.assertEqual(vitals_receipt_only["volume"]["current_7d_avg"], 15.0)
        self.assertIsNone(vitals_receipt_only["volume"]["prior_7d_avg"])
        self.assertEqual(
            vitals_receipt_only["volume"]["direction"], "insufficient_history"
        )
        self.assertEqual(vitals_receipt_only["volume"]["unknown_story_count_days"], 2)

        # Scenario 2: Recorded story counts (via stories / story_count / new_stories)
        # are preferred over receipt URL counts, even when receipt URLs are also present
        # or merged with a receipt-only record for the same day.
        prior_briefing = copy.deepcopy(briefing)
        prior_briefing["report_date"] = "2026-11-26"
        mixed_records = [
            *history_records_from_publication_history(receipt_only_history),
            {
                "report_date": "2026-12-03",
                "new_stories": 15,
                "receipt_urls": list(briefing["receipt_urls"]),
            },
            prior_briefing,
        ]
        vitals_recorded = compute_vitals(briefing, history_records=mixed_records)
        self.assertEqual(vitals_recorded["window"]["current_days_with_data"], 2)
        self.assertEqual(vitals_recorded["window"]["prior_days_with_data"], 1)
        self.assertEqual(vitals_recorded["volume"]["unknown_story_count_days"], 0)
        self.assertEqual(vitals_recorded["volume"]["current_7d_avg"], 15.0)
        self.assertEqual(vitals_recorded["volume"]["prior_7d_avg"], 15.0)
        self.assertEqual(vitals_recorded["volume"]["delta_per_day"], 0.0)
        self.assertEqual(vitals_recorded["volume"]["direction"], "steady")

    def test_markdown_escaping_of_external_strings(self) -> None:
        briefing = _make_briefing(
            report_date="2026-12-04",
            stories=[
                _make_story(
                    1,
                    publisher="Lab <script>*[1]|_",
                    category="frontier_lab",
                )
            ],
            catch_up=[
                {
                    "title": "Catch up",
                    "url": "https://example.com/c1",
                    "canonical_url": "https://example.com/c1",
                    "source": "Src [bad](https://evil.example) & <tag>",
                    "published": "2026-12-02T00:00:00+00:00",
                    "previous_report_date": "2026-12-02",
                }
            ],
            diagnostics=[
                {
                    "source": "Feed *broken* <x>",
                    "message": "Error [500] `boom` & <raw>",
                }
            ],
        )
        history = [
            {
                "report_date": "2026-12-03",
                "story_count": 2,
                "diagnostics": [
                    {
                        "source": "Feed *broken* <x>",
                        "message": "Error [500] `boom` & <raw>",
                    }
                ],
            },
            {
                "report_date": "2026-12-02",
                "story_count": 2,
                "diagnostics": [
                    {
                        "source": "Feed *broken* <x>",
                        "message": "Error [500] `boom` & <raw>",
                    }
                ],
            },
        ]

        vitals = compute_vitals(briefing, history_records=history)
        md = render_vitals_markdown(vitals, include_pulse_addendum=True)

        self.assertNotIn("<script>", md)
        self.assertNotIn("<tag>", md)
        self.assertNotIn("<raw>", md)
        self.assertNotIn("[bad](https://evil.example)", md)
        self.assertIn("&lt;script&gt;", md)
        self.assertIn(r"\*\[1\]\|\_", md)
        self.assertIn(r"Feed \*broken\* &lt;x&gt;", md)
        self.assertIn(r"Error \[500\] \`boom\` &amp; &lt;raw&gt;", md)

    def test_zero_stories_and_zero_prior_baseline(self) -> None:
        briefing = _make_briefing(report_date="2026-12-04", stories=[])
        history = [{"report_date": "2026-11-25", "story_count": 0}]
        vitals = compute_vitals(briefing, history_records=history)

        self.assertEqual(vitals["volume"]["current_7d_avg"], 0.0)
        self.assertEqual(vitals["volume"]["prior_7d_avg"], 0.0)
        self.assertIsNone(vitals["volume"]["delta_pct"])
        self.assertEqual(vitals["volume"]["direction"], "steady")
        self.assertTrue(render_pulse_addendum(vitals))
        md = render_vitals_markdown(vitals)
        self.assertIn("None recorded.", md)
        self.assertIn("None (no catch-up stories active).", md)

    def test_empty_list_history_and_immutability(self) -> None:
        briefing = load_briefing(SAMPLE_BRIEFING_PATH)
        snapshot = copy.deepcopy(briefing)
        vitals = compute_vitals(briefing, history_records=[])
        self.assertEqual(briefing, snapshot)
        self.assertEqual(vitals["window"]["history_status"], "empty")


if __name__ == "__main__":
    unittest.main()
