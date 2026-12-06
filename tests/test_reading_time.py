from __future__ import annotations

import copy
import unittest
from pathlib import Path

from scripts.briefing_schema import load_briefing, validate_briefing
from scripts.reading_time import (
    compute_read_minutes,
    enrich_reading_times,
    format_read_time,
)

SAMPLE_BRIEFING_PATH = Path(__file__).parent / "fixtures" / "sample_briefing.json"


def _make_story(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": 1,
        "rank": 1,
        "title": "Sample AI Engineering Story",
        "url": "https://example.com/ai-story",
        "canonical_url": "https://example.com/ai-story",
        "source": "Example Engineering",
        "publisher": "Example",
        "category": "engineering",
        "published": "2026-12-04T12:00:00+00:00",
        "rank_score": 3.5,
        "stars": 4,
        "word_count": 0,
        "read_minutes": None,
        "content_provenance": "summary",
        "evidence_stats": None,
        "answers": None,
        "alternate_coverage": [],
        "clairic_detail": None,
        "title_gloss": None,
    }
    base.update(overrides)
    return base


def _make_briefing(stories: list[dict[str, object]]) -> dict[str, object]:
    indexed_stories = []
    receipt_urls = []
    for idx, story in enumerate(stories, 1):
        entry = copy.deepcopy(story)
        entry["id"] = idx
        entry["rank"] = idx
        url = f"https://example.com/story-{idx}"
        entry["url"] = url
        entry["canonical_url"] = url
        receipt_urls.append(url)
        indexed_stories.append(entry)
    return validate_briefing(
        {
            "schema_version": 1,
            "generated_at": "2026-12-04T14:47:00+00:00",
            "report_date": "2026-12-04",
            "lookback_hours": 72,
            "selection": "rules",
            "model": None,
            "policy": None,
            "history_enabled": False,
            "stories": indexed_stories,
            "catch_up": [],
            "previous_report_dates": [],
            "legacy_release_count": 0,
            "diagnostics": [],
            "receipt_urls": sorted(receipt_urls),
        }
    )


class ReadingTimeTests(unittest.TestCase):
    def test_compute_read_minutes_uses_225_wpm_ceiling(self) -> None:
        self.assertEqual(compute_read_minutes(100), 1)
        self.assertEqual(compute_read_minutes(225), 1)
        self.assertEqual(compute_read_minutes(226), 2)
        self.assertEqual(compute_read_minutes(1120), 5)
        with self.assertRaises(ValueError):
            compute_read_minutes(0)
        with self.assertRaises(ValueError):
            compute_read_minutes(True)  # type: ignore[arg-type]

    def test_feed_content_preserved_for_rss_and_atom(self) -> None:
        rss_story = _make_story(
            word_count=900,
            read_minutes=4,
            content_provenance="rss_content",
            evidence_stats={
                "word_count": 450,
                "provenance": "rss_content",
                "completeness": "partial",
                "truncated": True,
            },
        )
        atom_story = _make_story(
            word_count=451,
            read_minutes=None,
            content_provenance="atom_content",
            evidence_stats=None,
        )
        briefing = _make_briefing([rss_story, atom_story])
        enriched, stats = enrich_reading_times(briefing)
        validate_briefing(enriched)

        self.assertEqual(
            stats, {"feed": 2, "extracted": 0, "partial": 0, "unavailable": 0}
        )
        first, second = enriched["stories"]
        self.assertEqual(first["read_minutes"], 4)
        self.assertEqual(first["word_count"], 900)
        self.assertEqual(first["content_provenance"], "rss_content")
        self.assertEqual(format_read_time(first), "~4 min (feed content)")

        self.assertEqual(second["read_minutes"], 3)
        self.assertEqual(second["content_provenance"], "atom_content")
        self.assertEqual(format_read_time(second), "~3 min (feed content)")

    def test_extracted_body_full_and_unknown_completeness(self) -> None:
        full_story = _make_story(
            content_provenance="summary",
            evidence_stats={
                "word_count": 900,
                "provenance": "article_body",
                "completeness": "full",
                "truncated": False,
            },
        )
        unknown_story = _make_story(
            content_provenance="missing",
            evidence_stats={
                "word_count": 100,
                "provenance": "article_body",
                "completeness": "unknown",
                "truncated": False,
            },
        )
        briefing = _make_briefing([full_story, unknown_story])
        enriched, stats = enrich_reading_times(briefing)
        validate_briefing(enriched)

        self.assertEqual(
            stats, {"feed": 0, "extracted": 2, "partial": 0, "unavailable": 0}
        )
        first, second = enriched["stories"]
        self.assertEqual(first["word_count"], 900)
        self.assertEqual(first["read_minutes"], 4)
        self.assertEqual(first["content_provenance"], "extracted_body")
        self.assertEqual(format_read_time(first), "~4 min (extracted body)")

        self.assertEqual(second["word_count"], 100)
        self.assertEqual(second["read_minutes"], 1)
        self.assertEqual(second["content_provenance"], "extracted_body")
        self.assertEqual(format_read_time(second), "~1 min (extracted body)")

    def test_partial_or_truncated_body_labeled_honestly(self) -> None:
        partial_only = _make_story(
            evidence_stats={
                "word_count": 1125,
                "provenance": "article_body",
                "completeness": "partial",
                "truncated": False,
            }
        )
        truncated_only = _make_story(
            evidence_stats={
                "word_count": 1126,
                "provenance": "article_body",
                "completeness": "full",
                "truncated": True,
            }
        )
        both = _make_story(
            evidence_stats={
                "word_count": 1890,
                "provenance": "article_body",
                "completeness": "partial",
                "truncated": True,
            }
        )
        briefing = _make_briefing([partial_only, truncated_only, both])
        enriched, stats = enrich_reading_times(briefing)
        validate_briefing(enriched)

        self.assertEqual(
            stats, {"feed": 0, "extracted": 0, "partial": 3, "unavailable": 0}
        )
        labels = [format_read_time(story) for story in enriched["stories"]]
        self.assertEqual(
            labels,
            [
                "~5+ min (partial body)",
                "~6+ min (partial body)",
                "~9+ min (partial body)",
            ],
        )
        for story in enriched["stories"]:
            self.assertEqual(story["content_provenance"], "partial_body")

    def test_short_body_and_non_qualifying_evidence_return_none(self) -> None:
        short_body = _make_story(
            evidence_stats={
                "word_count": 99,
                "provenance": "article_body",
                "completeness": "full",
                "truncated": False,
            }
        )
        short_feed_no_body = _make_story(
            word_count=80,
            read_minutes=1,
            content_provenance="rss_content",
            evidence_stats=None,
        )
        title_only = _make_story(
            evidence_stats={
                "word_count": 12,
                "provenance": "title_only",
                "completeness": "unknown",
                "truncated": False,
            }
        )
        public_preview_long = _make_story(
            evidence_stats={
                "word_count": 300,
                "provenance": "public_preview",
                "completeness": "partial",
                "truncated": False,
            }
        )
        unavailable_evidence = _make_story(
            evidence_stats={
                "word_count": 0,
                "provenance": "unavailable",
                "completeness": "unknown",
                "truncated": False,
            }
        )
        no_evidence = _make_story(evidence_stats=None)

        briefing = _make_briefing(
            [
                short_body,
                short_feed_no_body,
                title_only,
                public_preview_long,
                unavailable_evidence,
                no_evidence,
            ]
        )
        enriched, stats = enrich_reading_times(briefing)
        validate_briefing(enriched)

        self.assertEqual(
            stats, {"feed": 0, "extracted": 0, "partial": 0, "unavailable": 6}
        )
        for story in enriched["stories"]:
            self.assertIsNone(story["read_minutes"])
            self.assertIsNone(format_read_time(story))

    def test_short_feed_falls_back_to_qualifying_article_body(self) -> None:
        story = _make_story(
            word_count=50,
            read_minutes=None,
            content_provenance="atom_content",
            evidence_stats={
                "word_count": 675,
                "provenance": "article_body",
                "completeness": "full",
                "truncated": False,
            },
        )
        briefing = _make_briefing([story])
        enriched, stats = enrich_reading_times(briefing)
        validate_briefing(enriched)

        self.assertEqual(
            stats, {"feed": 0, "extracted": 1, "partial": 0, "unavailable": 0}
        )
        item = enriched["stories"][0]
        self.assertEqual(item["word_count"], 675)
        self.assertEqual(item["read_minutes"], 3)
        self.assertEqual(item["content_provenance"], "extracted_body")
        self.assertEqual(format_read_time(item), "~3 min (extracted body)")

    def test_input_briefing_is_not_mutated_and_enrichment_is_idempotent(self) -> None:
        briefing = load_briefing(SAMPLE_BRIEFING_PATH)
        snapshot = copy.deepcopy(briefing)

        enriched_once, stats_once = enrich_reading_times(briefing)
        self.assertEqual(briefing, snapshot)

        enriched_once["stories"][0]["title"] = "Mutated Copy"
        self.assertEqual(briefing, snapshot)

        enriched_fresh, _ = enrich_reading_times(briefing)
        enriched_twice, stats_twice = enrich_reading_times(enriched_fresh)
        self.assertEqual(enriched_fresh, enriched_twice)
        self.assertEqual(stats_once, stats_twice)

    def test_sample_briefing_fixture(self) -> None:
        briefing = load_briefing(SAMPLE_BRIEFING_PATH)
        enriched, stats = enrich_reading_times(briefing)
        validate_briefing(enriched)

        self.assertEqual(
            stats,
            {"feed": 4, "extracted": 7, "partial": 1, "unavailable": 3},
        )
        self.assertEqual(sum(stats.values()), len(enriched["stories"]))

        by_rank = {story["rank"]: story for story in enriched["stories"]}
        self.assertEqual(format_read_time(by_rank[1]), "~5 min (extracted body)")
        self.assertEqual(format_read_time(by_rank[3]), "~9+ min (partial body)")
        self.assertIsNone(format_read_time(by_rank[6]))
        self.assertEqual(format_read_time(by_rank[7]), "~15 min (feed content)")
        self.assertIsNone(format_read_time(by_rank[11]))
        self.assertEqual(format_read_time(by_rank[12]), "~2 min (feed content)")
        self.assertIsNone(format_read_time(by_rank[15]))

        for raw_story, enriched_story in zip(
            briefing["stories"], enriched["stories"], strict=True
        ):
            self.assertEqual(
                format_read_time(raw_story), format_read_time(enriched_story)
            )

    def test_empty_briefing_stories(self) -> None:
        briefing = _make_briefing([])
        enriched, stats = enrich_reading_times(briefing)
        validate_briefing(enriched)
        self.assertEqual(
            stats, {"feed": 0, "extracted": 0, "partial": 0, "unavailable": 0}
        )
        self.assertEqual(enriched["stories"], [])


if __name__ == "__main__":
    unittest.main()
