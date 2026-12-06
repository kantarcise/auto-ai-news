"""Offline tests for the versioned briefing.json schema and builders."""

import copy
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import briefing_schema, generate_report
from scripts import production_model_report as production
from scripts.article_evidence import evidence
from scripts.generate_report import Source
from scripts.publication_history import receipt_comment
from tests.test_compare_model_reports import NOW, Provider, row, snapshot

FIXTURE = Path(__file__).parent / "fixtures" / "sample_briefing.json"


class BriefingSchemaTests(unittest.TestCase):
    def test_sample_fixture_validates_and_round_trips(self):
        loaded = briefing_schema.load_briefing(FIXTURE)
        self.assertEqual(loaded["schema_version"], 1)
        self.assertEqual(loaded["report_date"], "2026-12-04")
        self.assertTrue(loaded["history_enabled"])
        self.assertEqual(len(loaded["stories"]), 15)
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "briefing.json"
            briefing_schema.write_briefing(out, loaded)
            self.assertEqual(briefing_schema.load_briefing(out), loaded)

    def test_validate_enforces_strict_contract_invariants(self):
        base = briefing_schema.load_briefing(FIXTURE)

        bad_version = copy.deepcopy(base)
        bad_version["schema_version"] = 2
        with self.assertRaisesRegex(ValueError, "schema_version"):
            briefing_schema.validate_briefing(bad_version)

        bad_bool = copy.deepcopy(base)
        bad_bool["lookback_hours"] = True
        with self.assertRaisesRegex(ValueError, "integer"):
            briefing_schema.validate_briefing(bad_bool)

        naive_ts = copy.deepcopy(base)
        naive_ts["generated_at"] = "2026-12-04T14:47:00"
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            briefing_schema.validate_briefing(naive_ts)

        non_utc = copy.deepcopy(base)
        non_utc["generated_at"] = "2026-12-04T17:47:00+03:00"
        with self.assertRaisesRegex(ValueError, "UTC"):
            briefing_schema.validate_briefing(non_utc)

        week_date = copy.deepcopy(base)
        week_date["report_date"] = "2026-W49-5"
        with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
            briefing_schema.validate_briefing(week_date)

        extra_top = copy.deepcopy(base)
        extra_top["unexpected"] = "value"
        with self.assertRaisesRegex(ValueError, "unexpected"):
            briefing_schema.validate_briefing(extra_top)

        extra_story = copy.deepcopy(base)
        extra_story["stories"][0]["article_evidence"] = {"text": "leaked"}
        with self.assertRaisesRegex(ValueError, "unexpected"):
            briefing_schema.validate_briefing(extra_story)

        raw_text = copy.deepcopy(base)
        raw_text["stories"][0]["evidence_stats"]["text"] = "leaked article body"
        with self.assertRaisesRegex(ValueError, "raw article text"):
            briefing_schema.validate_briefing(raw_text)

        bad_scheme = copy.deepcopy(base)
        bad_scheme["stories"][0]["url"] = "javascript://example.com/alert(1)"
        with self.assertRaisesRegex(ValueError, "http\\(s\\)"):
            briefing_schema.validate_briefing(bad_scheme)

        ws_url = copy.deepcopy(base)
        ws_url["receipt_urls"][0] = "https://example.com/a b"
        with self.assertRaisesRegex(ValueError, "whitespace"):
            briefing_schema.validate_briefing(ws_url)

        non_canonical_receipt = copy.deepcopy(base)
        non_canonical_receipt["receipt_urls"][0] = (
            "https://allenai.org/blog/molmo3/?utm_source=x"
        )
        with self.assertRaisesRegex(ValueError, "canonical"):
            briefing_schema.validate_briefing(non_canonical_receipt)

        bad_canonical = copy.deepcopy(base)
        bad_canonical["stories"][0]["canonical_url"] = "https://other.example/x"
        with self.assertRaisesRegex(ValueError, "canonical_url"):
            briefing_schema.validate_briefing(bad_canonical)

        bad_rank = copy.deepcopy(base)
        bad_rank["stories"][1]["rank"] = 1
        with self.assertRaisesRegex(ValueError, "sequential"):
            briefing_schema.validate_briefing(bad_rank)

        dup_story = copy.deepcopy(base)
        dup_story["stories"][1]["url"] = dup_story["stories"][0]["url"]
        dup_story["stories"][1]["canonical_url"] = dup_story["stories"][0][
            "canonical_url"
        ]
        with self.assertRaisesRegex(ValueError, "Duplicate canonical_url"):
            briefing_schema.validate_briefing(dup_story)

        dup_catch_up = copy.deepcopy(base)
        dup_catch_up["catch_up"].append(copy.deepcopy(dup_catch_up["catch_up"][0]))
        with self.assertRaisesRegex(ValueError, "Duplicate canonical_url in catch_up"):
            briefing_schema.validate_briefing(dup_catch_up)

        missing_model = copy.deepcopy(base)
        missing_model["model"] = None
        with self.assertRaisesRegex(ValueError, "model"):
            briefing_schema.validate_briefing(missing_model)

        rules_with_model = copy.deepcopy(base)
        rules_with_model["selection"] = "rules"
        with self.assertRaisesRegex(ValueError, "model must be null"):
            briefing_schema.validate_briefing(rules_with_model)

        bad_stars = copy.deepcopy(base)
        bad_stars["stories"][0]["stars"] = 6
        with self.assertRaisesRegex(ValueError, "between 1 and 5"):
            briefing_schema.validate_briefing(bad_stars)

        nan_score = copy.deepcopy(base)
        nan_score["stories"][0]["rank_score"] = float("nan")
        with self.assertRaisesRegex(ValueError, "finite"):
            briefing_schema.validate_briefing(nan_score)

    def test_end_to_end_collect_items_with_summary_and_grouped_stories(self):
        """Real collect_items() output ('summary' provenance + alternate_coverage) exports cleanly."""
        import email.utils

        title = "An AI model release with six shared tokens"
        pub_a = email.utils.format_datetime(NOW - dt.timedelta(hours=3))
        pub_b = email.utils.format_datetime(NOW - dt.timedelta(hours=2))
        feed_a = (
            f"<rss><channel><item><title>{title}</title>"
            "<link>https://lab-a.example/model</link>"
            "<description>Short summary of the AI model release.</description>"
            f"<pubDate>{pub_a}</pubDate>"
            "</item></channel></rss>"
        )
        feed_b = (
            f"<rss><channel><item><title>{title}</title>"
            "<link>https://lab-b.example/model</link>"
            "<description>Short summary on mirror blog.</description>"
            f"<pubDate>{pub_b}</pubDate>"
            "</item></channel></rss>"
        )
        src_a = Source(
            "Lab A",
            "https://lab-a.example",
            "https://lab-a.example/rss.xml",
            4,
            category="frontier_lab",
            publisher="Lab A",
        )
        src_b = Source(
            "Lab B",
            "https://lab-b.example",
            "https://lab-b.example/rss.xml",
            4,
            category="engineering",
            publisher="Lab B",
        )

        def fake_fetch(url, timeout=15):
            return (200, url, feed_a if "lab-a" in url else feed_b)

        evaluation = {}
        with (
            patch.object(generate_report, "fetch_url", side_effect=fake_fetch),
            patch.object(
                generate_report, "check_url_accessible", return_value=(True, "")
            ),
        ):
            items, diagnostics = generate_report.collect_items(
                [src_a, src_b],
                NOW,
                evaluation=evaluation,
                evaluation_defer_article_content=True,
                published_urls={},
                previously_included=[],
            )
            baseline_md = generate_report.render_report(items, diagnostics, NOW, 72)

        for entry in evaluation["collection"]:
            entry["article_evidence"] = evidence(
                "Detailed engineering benchmark text with 32 GB per GPU. " * 20,
                "article_body",
            )
        day = NOW.date().isoformat()
        evaluation["publication_history"] = {
            "report_date": day,
            "published": {},
            "report_dates": [],
            "legacy_release_count": 0,
        }
        evaluation["previously_included"] = [
            {
                "title": "Old story",
                "url": "https://example.com/old",
                "source": "Lab A",
                "published": "2026-10-08T12:00:00+03:00",
                "previous_report_date": "2026-10-08",
            },
            {
                "title": "Old story duplicate",
                "url": "https://example.com/old/?utm_source=feed",
                "source": "Lab A",
                "published": "2026-10-08T12:00:00+03:00",
                "previous_report_date": "2026-10-09",
            },
        ]

        text, status, briefing = production.select_report_with_briefing(
            baseline_md, evaluation, provider=Provider()
        )
        self.assertEqual(status["selection"], "model-assisted")
        self.assertEqual(briefing["selection"], "model-assisted")
        self.assertEqual(len(briefing["stories"]), 1)
        story = briefing["stories"][0]
        self.assertEqual(story["content_provenance"], "summary")
        self.assertEqual(len(story["alternate_coverage"]), 1)
        self.assertEqual(len(briefing["catch_up"]), 1)
        self.assertEqual(briefing["catch_up"][0]["previous_report_date"], "2026-10-09")
        self.assertEqual(
            briefing["catch_up"][0]["published"], "2026-10-08T09:00:00+00:00"
        )
        self.assertIn(title, text)

    def test_rules_fallback_preserves_same_day_receipt_and_cli_briefing_output(self):
        captured = snapshot([row(0), row(1, admit=False)])
        day = NOW.date().isoformat()
        captured["publication_history"] = {
            "report_date": day,
            "published": {day: ["https://example.com/already-today?utm_source=old"]},
            "report_dates": ["2026-10-09"],
            "legacy_release_count": 3,
        }
        baseline = "# Daily AI News\n\nBaseline.\n" + receipt_comment(
            day, ["https://example.com/0", "https://example.com/already-today"]
        )

        # Partial failure falls back cleanly with null model/answers AND preserves same-day history.
        _, status, fallback_briefing = production.select_report_with_briefing(
            baseline, captured, provider=Provider(fail_after=1)
        )
        self.assertEqual(status["selection"], "rules-fallback")
        self.assertEqual(fallback_briefing["selection"], "rules-fallback")
        self.assertIsNone(fallback_briefing["model"])
        self.assertIsNone(fallback_briefing["policy"])
        self.assertTrue(fallback_briefing["history_enabled"])
        self.assertEqual(len(fallback_briefing["stories"]), 1)
        self.assertIsNone(fallback_briefing["stories"][0]["answers"])
        self.assertEqual(
            fallback_briefing["receipt_urls"],
            ["https://example.com/0", "https://example.com/already-today"],
        )

        # Naive datetime rejected by build_minimal_briefing.
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            briefing_schema.build_minimal_briefing(
                baseline,
                selection="rules",
                generated_at=dt.datetime(2026, 10, 10, 12, 0),
            )

        # Minimal briefing in rules-only mode parses baseline receipt.
        minimal = briefing_schema.build_minimal_briefing(
            baseline,
            selection="rules",
            generated_at=dt.datetime(2026, 10, 10, 12, 0, tzinfo=dt.UTC),
        )
        self.assertEqual(minimal["report_date"], day)
        self.assertTrue(minimal["history_enabled"])
        self.assertEqual(
            minimal["receipt_urls"],
            ["https://example.com/0", "https://example.com/already-today"],
        )

        # CLI --briefing-output writes validated file under model-assisted, rules, and force-fallback.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base_path = root / "baseline.md"
            cap_path = root / "capture.json"
            out_path = root / "report.md"
            status_path = root / "status.json"
            briefing_path = root / "briefing.json"
            base_path.write_text(baseline, encoding="utf-8")
            cap_path.write_text(json.dumps(captured), encoding="utf-8")

            with patch.object(
                production.comparison, "LazyCloudflare", return_value=Provider()
            ):
                production.main(
                    [
                        "--baseline-report",
                        str(base_path),
                        "--snapshot",
                        str(cap_path),
                        "--output",
                        str(out_path),
                        "--status-output",
                        str(status_path),
                        "--briefing-output",
                        str(briefing_path),
                    ]
                )
            exported = briefing_schema.load_briefing(briefing_path)
            self.assertEqual(exported["selection"], "model-assisted")
            self.assertEqual(len(exported["stories"]), 2)

            production.main(
                [
                    "--baseline-report",
                    str(base_path),
                    "--output",
                    str(out_path),
                    "--status-output",
                    str(status_path),
                    "--briefing-output",
                    str(briefing_path),
                    "--mode",
                    "rules",
                ]
            )
            self.assertEqual(
                briefing_schema.load_briefing(briefing_path)["selection"], "rules"
            )

            production.main(
                [
                    "--baseline-report",
                    str(base_path),
                    "--output",
                    str(out_path),
                    "--status-output",
                    str(status_path),
                    "--briefing-output",
                    str(briefing_path),
                    "--force-fallback",
                ]
            )
            self.assertEqual(
                briefing_schema.load_briefing(briefing_path)["selection"],
                "rules-fallback",
            )

            with self.assertRaises(SystemExit):
                production.main(
                    [
                        "--baseline-report",
                        str(base_path),
                        "--output",
                        str(out_path),
                        "--status-output",
                        str(status_path),
                        "--briefing-output",
                        str(status_path),
                    ]
                )
