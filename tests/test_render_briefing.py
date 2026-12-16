"""End-to-end offline tests for the Wave 2 v2 briefing renderer."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import briefing_schema, render_briefing
from scripts.publication_history import RECEIPT

SAMPLE_BRIEFING_PATH = (
    Path(__file__).resolve().parent / "fixtures" / "sample_briefing.json"
)


def _load_sample() -> dict:
    return json.loads(SAMPLE_BRIEFING_PATH.read_text(encoding="utf-8"))


def _make_quiet_day_briefing() -> dict:
    sample = _load_sample()
    quiet = copy.deepcopy(sample)
    quiet["stories"] = [
        copy.deepcopy(sample["stories"][0]),
        copy.deepcopy(sample["stories"][1]),
    ]
    quiet["stories"][0]["rank"] = 1
    quiet["stories"][1]["rank"] = 2
    quiet["catch_up"] = []
    quiet["receipt_urls"] = sorted(
        {
            quiet["stories"][0]["canonical_url"],
            quiet["stories"][1]["canonical_url"],
        }
    )
    return quiet


class RenderBriefingTests(unittest.TestCase):
    def test_full_model_assisted_v2_on_sample_briefing(self):
        briefing = _load_sample()
        bullets_json = json.dumps(
            [
                "Google Research launched MedGemma 2 for health AI developers [#2].",
                "MiniMax M4 uses 2.74T total parameters and 66B active parameters [#4].",
            ]
        )

        def fake_insights(_payload: str) -> str:
            return bullets_json

        def fake_gloss(title: str) -> str | None:
            if "JuiceFS" in title:
                return "JuiceFS P2P Warmup: Sharing Cache Across GPU Nodes"
            if "Kanana-2-audio-encoder" in title:
                return "Building Kanana-2-audio-encoder for Real-Time Speech"
            return None

        rendered, status = render_briefing.render_briefing(
            briefing,
            layout="pillars",
            enable_insights=True,
            enable_vitals=True,
            enable_title_gloss=True,
            insights_request_fn=fake_insights,
            gloss_translate_fn=fake_gloss,
        )

        # Header, Pulse, Insights, 4 Pillars, Rollup, Clairic, Gloss, Catch-up, Vitals
        self.assertIn("# Daily AI News", rendered)
        self.assertIn("## Daily AI Pulse — Major Launch Day", rendered)
        self.assertIn("~37+ min", rendered)
        self.assertIn("## Today's Key Shifts", rendered)
        self.assertIn("## Launches & Research", rendered)
        self.assertIn("## Deep Engineering & Systems", rendered)
        self.assertIn("## Analysis, Safety & Policy", rendered)
        self.assertIn("## Ecosystem & Product Updates", rendered)
        self.assertIn("Also available on:", rendered)
        self.assertIn("Source detail (Clairic, English rendering):", rendered)
        self.assertIn(
            "(JuiceFS P2P Warmup: Sharing Cache Across GPU Nodes)",
            rendered,
        )
        self.assertIn(
            "Previously included — catch up (2 stories)",
            rendered,
        )
        self.assertIn(
            "Last included: [2026\\-12\\-03](https://github.com/kantarcise/auto-ai-news/releases/tag/daily-2026-12-03)",
            rendered,
        )
        self.assertNotIn("first included", rendered)
        self.assertIn("<summary>Previous daily reports</summary>", rendered)
        for prev_date in briefing["previous_report_dates"]:
            self.assertIn(
                f"https://github.com/kantarcise/auto-ai-news/releases/tag/daily-{prev_date}",
                rendered,
            )
        self.assertIn(
            "[View full report history](https://github.com/kantarcise/auto-ai-news/releases)",
            rendered,
        )
        self.assertIn("7-Day AI Vitals", rendered)
        self.assertIn("Reading-time coverage:", rendered)
        self.assertNotIn("Read time unknown", rendered)

        # Publication receipt preserves all 16 canonical URLs (primary + alternates + rollups)
        receipts = RECEIPT.findall(rendered)
        self.assertEqual(len(receipts), 1)
        receipt = json.loads(receipts[0])
        self.assertEqual(receipt["report_date"], briefing["report_date"])
        self.assertEqual(set(receipt["urls"]), set(briefing["receipt_urls"]))
        self.assertEqual(status["layout"], "pillars")
        self.assertEqual(status["pulse_mode"], "Major Launch Day")
        self.assertEqual(status["receipt_url_count"], len(briefing["receipt_urls"]))

    def test_merge_clairic_from_flat_report_unescapes_cleanly(self):
        briefing = _load_sample()
        # Clear MiniMax Clairic detail so it must be recovered from flat report.
        minimax = next(s for s in briefing["stories"] if "MiniMax M4" in s["title"])
        minimax["clairic_detail"] = None

        flat_report = (
            "# Daily AI News\n\n"
            "## New articles\n\n"
            "4. **[MiniMax M4: The Intelligence Frontier](https://www.minimax.io/blog/m4)**  \n"
            "   ★★★★☆ · MiniMax · 2026-12-04 · Read time unknown (no article text)  \n"
            "   Source detail (Clairic, English rendering) · MiniMax M4 uses 2\\.74T params &amp; 1M context\\.\n"
        )
        merged, count = render_briefing.merge_clairic_from_report(briefing, flat_report)
        self.assertEqual(count, 1)
        merged_minimax = next(
            s for s in merged["stories"] if "MiniMax M4" in s["title"]
        )
        self.assertEqual(
            merged_minimax["clairic_detail"],
            {
                "text": "MiniMax M4 uses 2.74T params & 1M context.",
                "english_rendering": True,
            },
        )

    def test_rules_fallback_layout_and_disclosure(self):
        briefing = _load_sample()
        briefing["selection"] = "rules-fallback"
        briefing["model"] = None
        briefing["policy"] = None
        for story in briefing["stories"]:
            story["answers"] = None
            story["clairic_detail"] = None

        called_insights = False

        def fail_if_called(_payload: str) -> str:
            nonlocal called_insights
            called_insights = True
            return "[]"

        rendered, status = render_briefing.render_briefing(
            briefing,
            layout="pillars",
            enable_insights=True,
            enable_vitals=True,
            enable_title_gloss=False,
            insights_request_fn=fail_if_called,
        )
        self.assertFalse(called_insights)
        self.assertIn("Model selection unavailable", rendered)
        self.assertNotIn("## Today's Key Shifts", rendered)
        self.assertIn("## Launches & Research", rendered)
        self.assertEqual(status["selection"], "rules-fallback")
        self.assertEqual(len(RECEIPT.findall(rendered)), 1)

    def test_minimal_unstructured_rules_preserves_flat_fallback_report(self):
        baseline = (
            "# Daily AI News\n\n1 new story.\n\n"
            '<!-- auto-ai-news-publication-v1: {"schema_version": 1, "report_date": "2026-12-04", "urls": ["https://example.com/a"]} -->\n'
        )
        minimal = briefing_schema.build_minimal_briefing(baseline, selection="rules")
        rendered, status = render_briefing.render_briefing(
            minimal,
            layout="pillars",
            flat_fallback_report=baseline,
        )
        self.assertEqual(rendered, baseline)
        self.assertTrue(status["used_flat_fallback_report"])

    def test_minimal_model_assisted_and_empty_receipt_rules_preserve_flat_report(self):
        model_report = (
            "# Daily AI News\n\n1 new story.\n\n"
            "1. **[One AI Story](https://example.com/story)**\n\n"
            '<!-- auto-ai-news-publication-v1: {"schema_version": 1, "report_date": "2026-12-04", "urls": ["https://example.com/story"]} -->\n'
        )
        minimal_model = briefing_schema.build_minimal_briefing(
            model_report,
            selection="model-assisted",
            model="@cf/cloudflare/clef",
            policy="content-shadow-v1",
        )
        rendered_model, status_model = render_briefing.render_briefing(
            minimal_model,
            layout="pillars",
            flat_fallback_report=model_report,
        )
        self.assertEqual(rendered_model, model_report)
        self.assertTrue(status_model["used_flat_fallback_report"])

        empty_rules_report = (
            "# Daily AI News\n\n0 new stories.\n\n"
            "- **Broken Source:** Skipped: HTTP 503\n\n"
            '<!-- auto-ai-news-publication-v1: {"schema_version": 1, "report_date": "2026-12-04", "urls": []} -->\n'
        )
        minimal_empty_rules = briefing_schema.build_minimal_briefing(
            empty_rules_report,
            selection="rules",
        )
        rendered_rules, status_rules = render_briefing.render_briefing(
            minimal_empty_rules,
            layout="pillars",
            flat_fallback_report=empty_rules_report,
        )
        self.assertEqual(rendered_rules, empty_rules_report)
        self.assertIn("Broken Source", rendered_rules)
        self.assertTrue(status_rules["used_flat_fallback_report"])

    def test_empty_briefing_renders_quiet_day_and_empty_receipt(self):
        briefing = _load_sample()
        briefing["stories"] = []
        briefing["catch_up"] = []
        briefing["receipt_urls"] = []

        rendered, status = render_briefing.render_briefing(
            briefing,
            enable_title_gloss=False,
            insights_request_fn=lambda _: "[]",
            flat_fallback_report="# Unused flat fallback\n",
        )
        self.assertIn("0 new stories", rendered)
        self.assertIn("## Daily AI Pulse — Quiet Day", rendered)
        self.assertNotIn("## Today's Key Shifts", rendered)
        self.assertFalse(status["used_flat_fallback_report"])
        self.assertEqual(status["story_count"], 0)
        receipt = json.loads(RECEIPT.findall(rendered)[0])
        self.assertEqual(receipt["urls"], [])

    def test_receipt_only_history_labels_labs_today_not_7d(self):
        briefing = _load_sample()
        receipt_only_history = {
            "report_date": "2026-12-04",
            "published": {
                "2026-12-03": ["https://example.com/prior-1"],
            },
        }
        rendered, _ = render_briefing.render_briefing(
            briefing,
            enable_insights=False,
            enable_vitals=True,
            enable_title_gloss=False,
            history_records=receipt_only_history,
        )
        self.assertIn("Active frontier & research labs (today)", rendered)
        self.assertNotIn("Active frontier & research labs (7d)", rendered)

        structured_history = [
            {
                "report_date": "2026-12-03",
                "story_count": 10,
                "active_frontier_labs": [
                    {
                        "publisher": "OpenAI",
                        "category": "frontier_lab",
                        "story_count": 1,
                    },
                    {
                        "publisher": "YesterdayOnly",
                        "category": "research",
                        "story_count": 2,
                    },
                ],
            }
        ]
        rendered_7d, _ = render_briefing.render_briefing(
            briefing,
            enable_insights=False,
            enable_vitals=True,
            enable_title_gloss=False,
            history_records=structured_history,
        )
        self.assertIn("Active frontier & research labs (7d)", rendered_7d)
        self.assertIn("YesterdayOnly (2)", rendered_7d)
        # Sample briefing has 2 OpenAI stories today + 1 yesterday = 3.
        self.assertIn("OpenAI (3)", rendered_7d)

    def test_flat_layout_handles_missing_published_date(self):
        briefing = _make_quiet_day_briefing()
        briefing["stories"][0]["published"] = None
        rendered, status = render_briefing.render_briefing(
            briefing,
            layout="flat",
            enable_insights=False,
            enable_vitals=False,
            enable_title_gloss=False,
        )
        self.assertIn("Date unknown", rendered)
        self.assertEqual(status["layout"], "flat")

    def test_quiet_day_fixture_skips_insights_and_keeps_receipt(self):
        quiet = _make_quiet_day_briefing()
        rendered, status = render_briefing.render_briefing(
            quiet,
            enable_insights=True,
            enable_vitals=True,
            enable_title_gloss=False,
            insights_request_fn=lambda _: "[]",
        )
        self.assertIn("2 new stories", rendered)
        self.assertIn("## Daily AI Pulse — Quiet Day", rendered)
        self.assertNotIn("## Today's Key Shifts", rendered)
        self.assertEqual(status["pulse_mode"], "Quiet Day")
        receipt = json.loads(RECEIPT.findall(rendered)[0])
        self.assertEqual(receipt["urls"], quiet["receipt_urls"])

    def test_skipped_sources_and_special_character_escaping(self):
        briefing = _make_quiet_day_briefing()
        briefing["stories"][0]["title"] = "AI <script> [alpha] *beta* & gamma"
        briefing["stories"][0]["source"] = "Lab <A> & *B*"
        briefing["diagnostics"] = [
            {
                "source": "Broken <Feed>",
                "message": "Skipped: HTTP 503 [upstream] & timeout",
            }
        ]
        rendered, _ = render_briefing.render_briefing(
            briefing,
            enable_insights=False,
            enable_vitals=True,
            enable_title_gloss=False,
        )
        self.assertNotIn("<script>", rendered)
        self.assertNotIn("<Feed>", rendered)
        self.assertIn("Source diagnostics", rendered)
        self.assertIn("HTTP 503", rendered)

    def test_kill_switch_flags_individually(self):
        briefing = _load_sample()
        insights_called = False
        gloss_called = False

        def fake_insights(_payload: str) -> str:
            nonlocal insights_called
            insights_called = True
            return json.dumps(
                [
                    "Google Research launched MedGemma 2 [#2].",
                    "MiniMax M4 uses 2.74T total parameters [#4].",
                ]
            )

        def fake_gloss(_title: str) -> str:
            nonlocal gloss_called
            gloss_called = True
            return "Translated Title"

        rendered, status = render_briefing.render_briefing(
            briefing,
            layout="flat",
            enable_insights=False,
            enable_vitals=False,
            enable_title_gloss=False,
            insights_request_fn=fake_insights,
            gloss_translate_fn=fake_gloss,
        )
        self.assertFalse(insights_called)
        self.assertFalse(gloss_called)
        self.assertIn("## New articles", rendered)
        self.assertNotIn("## Launches & Research", rendered)
        self.assertNotIn("## Today's Key Shifts", rendered)
        self.assertNotIn("7-Day AI Vitals", rendered)
        self.assertNotIn("_(English:", rendered)
        self.assertEqual(status["layout"], "flat")
        self.assertEqual(status["insights"]["status"], "disabled")
        self.assertFalse(status["vitals"]["shown"])

    def test_cli_end_to_end_offline(self):
        briefing = _load_sample()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            briefing_path = root / "briefing.json"
            output_path = root / "out.md"
            status_path = root / "status.json"
            history_path = root / "history.json"

            briefing_path.write_text(json.dumps(briefing), encoding="utf-8")
            history_path.write_text(
                json.dumps({"report_date": "2026-12-04", "published": {}}),
                encoding="utf-8",
            )
            with patch.dict("os.environ", {}, clear=True):
                code = render_briefing.main(
                    [
                        "--briefing",
                        str(briefing_path),
                        "--publication-history",
                        str(history_path),
                        "--output",
                        str(output_path),
                        "--status-output",
                        str(status_path),
                        "--layout",
                        "pillars",
                        "--insights",
                        "off",
                        "--vitals",
                        "on",
                        "--title-gloss",
                        "off",
                    ]
                )
            self.assertEqual(code, 0)
            out_md = output_path.read_text(encoding="utf-8")
            self.assertIn("## Daily AI Pulse — Major Launch Day", out_md)
            self.assertIn("## Launches & Research", out_md)
            self.assertIn("7-Day AI Vitals", out_md)
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["story_count"], 15)


if __name__ == "__main__":
    unittest.main()
