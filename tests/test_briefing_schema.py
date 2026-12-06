"""Offline tests for the versioned briefing.json schema and builders."""

import copy
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import briefing_schema
from scripts import production_model_report as production
from scripts.publication_history import receipt_comment
from tests.test_compare_model_reports import NOW, Provider, row, snapshot

FIXTURE = Path(__file__).parent / "fixtures" / "sample_briefing.json"


class BriefingSchemaTests(unittest.TestCase):
    def test_sample_fixture_validates_and_round_trips(self):
        loaded = briefing_schema.load_briefing(FIXTURE)
        self.assertEqual(loaded["schema_version"], 1)
        self.assertEqual(loaded["report_date"], "2026-12-04")
        self.assertEqual(len(loaded["stories"]), 15)
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "briefing.json"
            briefing_schema.write_briefing(out, loaded)
            self.assertEqual(briefing_schema.load_briefing(out), loaded)

    def test_validate_rejects_raw_text_naive_dates_bad_urls_and_bool_ints(self):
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

        raw_text = copy.deepcopy(base)
        raw_text["stories"][0]["evidence_stats"]["text"] = "leaked article body"
        with self.assertRaisesRegex(ValueError, "raw article text"):
            briefing_schema.validate_briefing(raw_text)

        bad_scheme = copy.deepcopy(base)
        bad_scheme["stories"][0]["url"] = "javascript://example.com/alert(1)"
        with self.assertRaisesRegex(ValueError, "http\\(s\\)"):
            briefing_schema.validate_briefing(bad_scheme)

        bad_canonical = copy.deepcopy(base)
        bad_canonical["stories"][0]["canonical_url"] = "https://other.example/x"
        with self.assertRaisesRegex(ValueError, "canonical_url"):
            briefing_schema.validate_briefing(bad_canonical)

        bad_stars = copy.deepcopy(base)
        bad_stars["stories"][0]["stars"] = 6
        with self.assertRaisesRegex(ValueError, "between 1 and 5"):
            briefing_schema.validate_briefing(bad_stars)

    def test_production_model_report_exports_sanitized_briefing_and_preserves_markdown(
        self,
    ):
        captured = snapshot(
            [
                row(0, title="An AI release with six detailed title tokens"),
                row(1, title="An AI release with six detailed title tokens"),
                row(2, admit=False, title="Recovered engineering deep dive"),
            ]
        )
        day = NOW.date().isoformat()
        captured["publication_history"] = {
            "report_date": day,
            "published": {day: ["https://example.com/earlier-today"]},
            "report_dates": ["2026-10-09"],
            "legacy_release_count": 12,
        }
        baseline = "# Daily AI News\n\nBaseline.\n" + receipt_comment(
            day, ["https://example.com/0"]
        )

        text_plain, status_plain = production.select_report(
            baseline, captured, provider=Provider()
        )
        text_with, status_with, briefing = production.select_report_with_briefing(
            baseline, captured, provider=Provider()
        )
        self.assertEqual(text_plain, text_with)
        self.assertEqual(status_plain["model_selected"], status_with["model_selected"])
        self.assertEqual(briefing["selection"], "model-assisted")
        self.assertEqual(briefing["model"], "@cf/cloudflare/clef")
        self.assertEqual(briefing["policy"], "content-shadow-v1")
        self.assertEqual(len(briefing["stories"]), 2)
        self.assertEqual(briefing["legacy_release_count"], 12)
        self.assertEqual(briefing["previous_report_dates"], ["2026-10-09"])
        # Alternate coverage preserves source and URL; no raw evidence text leaked.
        serialized = json.dumps(briefing)
        self.assertNotIn("Synthetic AI measurements", serialized)
        grouped = next(
            s for s in briefing["stories"] if s["url"] == "https://example.com/0"
        )
        self.assertEqual(
            grouped["alternate_coverage"],
            [{"source": "Source 1", "url": "https://example.com/1"}],
        )
        self.assertGreater(grouped["evidence_stats"]["word_count"], 0)
        self.assertEqual(grouped["answers"]["ai_subject"], "yes")
        self.assertIn("https://example.com/earlier-today", briefing["receipt_urls"])
        self.assertIn("https://example.com/1", briefing["receipt_urls"])

    def test_rules_fallback_and_cli_briefing_output(self):
        captured = snapshot([row(0), row(1, admit=False)])
        day = NOW.date().isoformat()
        baseline = "# Daily AI News\n\nBaseline.\n" + receipt_comment(
            day, ["https://example.com/0"]
        )

        # Partial failure falls back cleanly with null model/answers.
        _, status, fallback_briefing = production.select_report_with_briefing(
            baseline, captured, provider=Provider(fail_after=1)
        )
        self.assertEqual(status["selection"], "rules-fallback")
        self.assertEqual(fallback_briefing["selection"], "rules-fallback")
        self.assertIsNone(fallback_briefing["model"])
        self.assertIsNone(fallback_briefing["policy"])
        self.assertEqual(len(fallback_briefing["stories"]), 1)
        self.assertIsNone(fallback_briefing["stories"][0]["answers"])

        # Minimal briefing in rules-only mode parses baseline receipt.
        minimal = briefing_schema.build_minimal_briefing(
            baseline,
            selection="rules",
            generated_at=dt.datetime(2026, 10, 10, 12, 0, tzinfo=dt.UTC),
        )
        self.assertEqual(minimal["report_date"], day)
        self.assertEqual(minimal["receipt_urls"], ["https://example.com/0"])

        # CLI --briefing-output writes validated file and guards path collisions.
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
