"""Offline deterministic tests for pillar-structured briefing layout and rollup."""

from __future__ import annotations

import copy
import unittest
from pathlib import Path

from scripts.briefing_layout import (
    classify_story_pillar,
    organize_pillars,
    parse_availability_ping,
    render_pillars_markdown,
)
from scripts.briefing_schema import load_briefing
from scripts.generate_report import canonicalize_url

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SAMPLE_BRIEFING_PATH = FIXTURES / "sample_briefing.json"


def _make_story(
    *,
    story_id: int,
    rank: int,
    title: str,
    url: str,
    source: str = "Example Lab",
    publisher: str | None = None,
    category: str = "engineering",
    published: str | None = "2026-12-04T00:00:00+00:00",
    rank_score: float = 3.0,
    stars: int = 3,
    word_count: int = 0,
    read_minutes: int | None = None,
    content_provenance: str = "summary",
    answers: dict[str, str] | None = None,
    alternate_coverage: list[dict[str, str]] | None = None,
    clairic_detail: dict[str, object] | None = None,
    title_gloss: str | None = None,
) -> dict[str, object]:
    return {
        "id": story_id,
        "rank": rank,
        "title": title,
        "url": url,
        "canonical_url": canonicalize_url(url),
        "source": source,
        "publisher": publisher or source,
        "category": category,
        "published": published,
        "rank_score": rank_score,
        "stars": stars,
        "word_count": word_count,
        "read_minutes": read_minutes,
        "content_provenance": content_provenance,
        "evidence_stats": None,
        "answers": answers,
        "alternate_coverage": alternate_coverage or [],
        "clairic_detail": clairic_detail,
        "title_gloss": title_gloss,
    }


def _make_briefing(
    stories: list[dict[str, object]],
    *,
    selection: str = "model-assisted",
    model: str | None = "@cf/cloudflare/clef",
    policy: str | None = "content-shadow-v1",
    receipt_urls: list[str] | None = None,
) -> dict[str, object]:
    if selection != "model-assisted":
        model = None
        policy = None
    if receipt_urls is None:
        collected = [story["canonical_url"] for story in stories]
        for story in stories:
            collected.extend(
                canonicalize_url(alt["url"]) for alt in story["alternate_coverage"]
            )
        receipt_urls = sorted(set(collected))
    return {
        "schema_version": 1,
        "generated_at": "2026-12-04T14:47:00+00:00",
        "report_date": "2026-12-04",
        "lookback_hours": 72,
        "selection": selection,
        "model": model,
        "policy": policy,
        "history_enabled": True,
        "stories": stories,
        "catch_up": [],
        "previous_report_dates": [],
        "legacy_release_count": 0,
        "diagnostics": [],
        "receipt_urls": receipt_urls,
    }


def _pillars_by_key(organized: dict[str, object]) -> dict[str, dict[str, object]]:
    return {pillar["key"]: pillar for pillar in organized["pillars"]}


class BriefingLayoutTests(unittest.TestCase):
    def test_sample_briefing_pillars_and_rollup(self) -> None:
        briefing = load_briefing(SAMPLE_BRIEFING_PATH)
        before = copy.deepcopy(briefing)

        organized = organize_pillars(briefing)
        self.assertEqual(briefing, before)

        by_key = _pillars_by_key(organized)
        self.assertEqual(
            [pillar["key"] for pillar in organized["pillars"]],
            [
                "launches_and_research",
                "deep_engineering",
                "analysis_safety_policy",
                "ecosystem_updates",
            ],
        )

        # Pillar 1: MedGemma 2, Molmo 3, MiniMax M4, Qwen 4, FLUX 3.1 Image in rank_score order.
        p1_ids = [story["id"] for story in by_key["launches_and_research"]["stories"]]
        self.assertEqual(p1_ids, [1986, 2096, 4044, 949, 3985])

        # Pillar 2: Databricks, NAVER D2, NVIDIA Developer, Kakao Tech in rank_score order.
        p2_ids = [story["id"] for story in by_key["deep_engineering"]["stories"]]
        self.assertEqual(p2_ids, [3946, 3755, 3655, 3775])

        # Pillar 3: LessWrong AI, OpenAI alignment in rank_score order.
        p3_ids = [story["id"] for story in by_key["analysis_safety_policy"]["stories"]]
        self.assertEqual(p3_ids, [2, 5001])

        # Pillar 4: non-matching MAI-Transcribe-2.5 ping + Intuit customer story.
        p4_ids = [story["id"] for story in by_key["ecosystem_updates"]["stories"]]
        self.assertEqual(p4_ids, [5004, 5005])

        # Rollup counts and attachment on MiniMax M4 and Qwen 4.
        self.assertEqual(organized["rolled_up_count"], 2)
        self.assertEqual(organized["story_count"], 13)
        self.assertEqual(organized["total_input_stories"], 15)

        p1_by_id = {
            story["id"]: story for story in by_key["launches_and_research"]["stories"]
        }
        self.assertEqual(
            [u["canonical_url"] for u in p1_by_id[4044]["availability_updates"]],
            ["https://vercel.com/changelog/minimax-m4-now-available-on-ai-gateway"],
        )
        self.assertEqual(
            [u["canonical_url"] for u in p1_by_id[949]["availability_updates"]],
            ["https://vercel.com/changelog/qwen4-35b-a3b-now-available-on-ai-gateway"],
        )
        self.assertEqual(p1_by_id[1986]["availability_updates"], [])
        self.assertEqual(p1_by_id[2096]["availability_updates"], [])
        self.assertEqual(p1_by_id[3985]["availability_updates"], [])

        # All receipt URLs including rolled-up availability pings and alternate coverage are kept.
        self.assertEqual(organized["receipt_urls"], sorted(briefing["receipt_urls"]))
        self.assertIn(
            "https://vercel.com/changelog/minimax-m4-now-available-on-ai-gateway",
            organized["receipt_urls"],
        )
        self.assertIn(
            "https://vercel.com/changelog/qwen4-35b-a3b-now-available-on-ai-gateway",
            organized["receipt_urls"],
        )
        self.assertIn(
            "https://huggingface.co/blog/allenai/molmo3",
            organized["receipt_urls"],
        )

        rendered = render_pillars_markdown(organized)
        self.assertIn("## Launches & Research", rendered)
        self.assertIn("## Deep Engineering & Systems", rendered)
        self.assertIn("## Analysis, Safety & Policy", rendered)
        self.assertIn("## Ecosystem & Product Updates", rendered)
        self.assertIn(
            "Also published by: [Hugging Face](https://huggingface.co/blog/allenai/molmo3)",
            rendered,
        )
        self.assertIn(
            "Also available on: [AI Gateway](https://vercel.com/changelog/minimax-m4-now-available-on-ai-gateway) (Vercel)",
            rendered,
        )
        self.assertIn(
            "Also available on: [AI Gateway](https://vercel.com/changelog/qwen4-35b-a3b-now-available-on-ai-gateway) (Vercel)",
            rendered,
        )
        self.assertIn(
            "Source detail (Clairic, English rendering): MiniMax M4 features 2\\.74T total parameters",
            rendered,
        )
        self.assertIn("★★★★☆ · Google Research · 2026-12-03\n", rendered)
        self.assertNotIn("Read time unknown", rendered)
        self.assertIn("MAI\\-Transcribe\\-2\\.5 now available on AI Gateway", rendered)
        self.assertNotIn("rules fallback", rendered)

    def test_rules_fallback_mode_classifies_and_rolls_up(self) -> None:
        briefing = load_briefing(SAMPLE_BRIEFING_PATH)
        briefing["selection"] = "rules-fallback"
        briefing["model"] = None
        briefing["policy"] = None
        for story in briefing["stories"]:
            story["answers"] = None

        organized = organize_pillars(briefing)
        by_key = _pillars_by_key(organized)

        self.assertEqual(
            [story["id"] for story in by_key["launches_and_research"]["stories"]],
            [1986, 2096, 4044, 949, 3985],
        )
        self.assertEqual(
            [story["id"] for story in by_key["deep_engineering"]["stories"]],
            [3946, 3755, 3655, 3775],
        )
        self.assertEqual(
            [story["id"] for story in by_key["analysis_safety_policy"]["stories"]],
            [2, 5001],
        )
        self.assertEqual(
            [story["id"] for story in by_key["ecosystem_updates"]["stories"]],
            [5004, 5005],
        )
        self.assertEqual(organized["rolled_up_count"], 2)

        rendered = render_pillars_markdown(organized)
        self.assertTrue(
            rendered.startswith(
                "**Model selection unavailable: pillar grouping uses the rules fallback.**\n"
            )
        )

    def test_empty_briefing(self) -> None:
        briefing = _make_briefing([], selection="rules")
        organized = organize_pillars(briefing)

        self.assertEqual(organized["story_count"], 0)
        self.assertEqual(organized["rolled_up_count"], 0)
        self.assertEqual(organized["total_input_stories"], 0)
        self.assertEqual(len(organized["pillars"]), 4)
        self.assertTrue(all(p["stories"] == [] for p in organized["pillars"]))

        rendered = render_pillars_markdown(organized)
        self.assertEqual(
            rendered,
            "No accessible AI-related articles found within the coverage window.\n",
        )

    def test_special_character_escaping_and_title_gloss(self) -> None:
        stories = [
            _make_story(
                story_id=1,
                rank=1,
                title="Introducing [Model*X] v2.0 <script>alert(1)</script>",
                url="https://example.com/blog/model(x)?a=1&b=2",
                source="Lab_[Alpha]*",
                category="frontier_lab",
                published=None,
                rank_score=4.5,
                stars=5,
                word_count=900,
                read_minutes=4,
                content_provenance="article_body",
                answers={
                    "ai_subject": "yes",
                    "engineering_detail": "yes",
                    "article_type": "research or model release",
                },
                alternate_coverage=[
                    {
                        "source": "Mirror [1] <tag>",
                        "url": "https://mirror.example.com/post(1)",
                    }
                ],
                clairic_detail={
                    "text": "Uses *sparse* routing & <4ms> latency [p99].",
                    "english_rendering": True,
                },
                title_gloss="Sparse [model] *release*",
            ),
            _make_story(
                story_id=2,
                rank=2,
                title="Model*X v2.0 now available on Cloud [GW]*",
                url="https://cloud.example.com/changelog/model-x(2)",
                source="Cloud_<Inc>",
                category="engineering",
                rank_score=2.0,
                stars=2,
                answers={
                    "ai_subject": "yes",
                    "engineering_detail": "no",
                    "article_type": "announcement or event",
                },
            ),
        ]
        briefing = _make_briefing(stories, receipt_urls=[])
        organized = organize_pillars(briefing)

        self.assertEqual(organized["rolled_up_count"], 1)
        # Receipt URLs are still populated even when input receipt_urls was empty.
        self.assertEqual(
            organized["receipt_urls"],
            sorted(
                [
                    "https://cloud.example.com/changelog/model-x(2)",
                    "https://example.com/blog/model(x)?a=1&b=2",
                    "https://mirror.example.com/post(1)",
                ]
            ),
        )

        rendered = render_pillars_markdown(organized)
        self.assertNotIn("<script>", rendered)
        self.assertNotIn("<tag>", rendered)
        self.assertNotIn("<4ms>", rendered)
        self.assertNotIn("<Inc>", rendered)
        self.assertIn(
            r"\[Model\*X\] v2\.0 &lt;script&gt;alert\(1\)&lt;/script&gt;", rendered
        )
        self.assertIn("https://example.com/blog/model%28x%29?a=1&b=2", rendered)
        self.assertIn(r"Sparse \[model\] \*release\*", rendered)
        self.assertIn(
            r"Lab\_\[Alpha\]\* · Date unknown · ~4 min (extracted body)", rendered
        )
        self.assertIn(
            r"Source detail (Clairic, English rendering): Uses \*sparse\* routing &amp; &lt;4ms&gt; latency \[p99\]\.",
            rendered,
        )
        self.assertIn(
            r"Also published by: [Mirror \[1\] &lt;tag&gt;](https://mirror.example.com/post%281%29)",
            rendered,
        )
        self.assertIn(
            r"Also available on: [Cloud \[GW\]\*](https://cloud.example.com/changelog/model-x%282%29) (Cloud\_&lt;Inc&gt;)",
            rendered,
        )

    def test_conservative_rollup_prevents_version_mismatch_and_handles_multiple_pings(
        self,
    ) -> None:
        stories = [
            _make_story(
                story_id=10,
                rank=1,
                title="Welcome Qwen 4.5: Next-gen open weights",
                url="https://qwen.example.com/blog/qwen-4-5",
                source="Qwen",
                category="frontier_lab",
                rank_score=4.2,
                stars=4,
                answers={
                    "ai_subject": "yes",
                    "engineering_detail": "yes",
                    "article_type": "research or model release",
                },
            ),
            _make_story(
                story_id=11,
                rank=2,
                title="Qwen 4 now available on AI Gateway",
                url="https://vercel.example.com/changelog/qwen-4",
                source="Vercel",
                category="engineering",
                rank_score=2.1,
                stars=2,
                answers={
                    "ai_subject": "yes",
                    "engineering_detail": "no",
                    "article_type": "announcement or event",
                },
            ),
            _make_story(
                story_id=12,
                rank=3,
                title="QWEN 4.5-72B-Instruct NOW AVAILABLE ON Amazon Bedrock",
                url="https://aws.example.com/bedrock/qwen-4-5",
                source="Amazon",
                category="engineering",
                rank_score=2.5,
                stars=3,
                answers={
                    "ai_subject": "yes",
                    "engineering_detail": "no",
                    "article_type": "announcement or event",
                },
            ),
            _make_story(
                story_id=13,
                rank=4,
                title="Qwen4.5 now available on AI Gateway",
                url="https://vercel.example.com/changelog/qwen-4-5",
                source="Vercel",
                category="engineering",
                rank_score=1.9,
                stars=2,
                answers={
                    "ai_subject": "yes",
                    "engineering_detail": "no",
                    "article_type": "announcement or event",
                },
            ),
        ]
        briefing = _make_briefing(stories)
        organized = organize_pillars(briefing)
        by_key = _pillars_by_key(organized)

        # Qwen 4 must NOT roll up under Qwen 4.5; it stays in Pillar 4.
        self.assertEqual(
            [s["id"] for s in by_key["ecosystem_updates"]["stories"]], [11]
        )
        # Both Qwen 4.5 pings roll up under story 10 in rank_score descending order.
        p1_story = by_key["launches_and_research"]["stories"][0]
        self.assertEqual(
            [u["platform"] for u in p1_story["availability_updates"]],
            ["Amazon Bedrock", "AI Gateway"],
        )

        rendered = render_pillars_markdown(organized)
        # Amazon is already in "Amazon Bedrock", so "(Amazon)" is not repeated.
        self.assertIn(
            "Also available on: [Amazon Bedrock](https://aws.example.com/bedrock/qwen-4-5); "
            "[AI Gateway](https://vercel.example.com/changelog/qwen-4-5) (Vercel)",
            rendered,
        )

    def test_engineering_detail_promotes_announcement_to_pillar2(self) -> None:
        story = _make_story(
            story_id=20,
            rank=1,
            title="Cloudflare Workers AI adds FP8 KV-cache compression",
            url="https://blog.cloudflare.com/fp8-kv-cache",
            source="Cloudflare",
            category="engineering",
            rank_score=3.2,
            stars=3,
            answers={
                "ai_subject": "yes",
                "engineering_detail": "yes",
                "article_type": "announcement or event",
            },
        )
        self.assertEqual(classify_story_pillar(story), "deep_engineering")
        self.assertIsNone(parse_availability_ping(story["title"]))

    def test_partial_body_reading_time_and_absent_label_omits_separator(self) -> None:
        briefing = load_briefing(SAMPLE_BRIEFING_PATH)
        # Simulate #67 enrichment on rank 3 (Molmo 3, id=2096) and extracted_body on rank 1.
        for story in briefing["stories"]:
            if story["id"] == 2096:
                story["word_count"] = 1890
                story["read_minutes"] = 9
                story["content_provenance"] = "partial_body"
            elif story["id"] == 3946:
                story["word_count"] = 1120
                story["read_minutes"] = 5
                story["content_provenance"] = "extracted_body"

        organized = organize_pillars(briefing)
        rendered = render_pillars_markdown(organized)

        self.assertIn("★★★★☆ · AI2 · 2026-12-03 · ~9+ min (partial body)", rendered)
        self.assertNotIn("AI2 · 2026-12-03 · ~9 min (feed content)", rendered)
        self.assertIn(
            "★★★★☆ · Databricks · 2026-12-03 · ~5 min (extracted body)", rendered
        )
        self.assertIn(
            "★★★★☆ · NAVER D2 · 2026-12-04 · ~15 min (feed content)", rendered
        )
        # Rank 6 (FLUX 3.1 Image) has read_minutes=None -> no trailing separator.
        self.assertIn("★★★★☆ · Black Forest Labs · 2026-12-03\n", rendered)
        self.assertNotIn("Black Forest Labs · 2026-12-03 ·", rendered)

        # Custom shared formatter hook (for Wave 2 integration) omits separator when None.
        custom_rendered = render_pillars_markdown(
            organized,
            read_time_formatter=lambda s: (
                "~9+ min (partial)" if s["id"] == 2096 else None
            ),
        )
        self.assertIn("★★★★☆ · AI2 · 2026-12-03 · ~9+ min (partial)", custom_rendered)
        self.assertIn("★★★★☆ · NAVER D2 · 2026-12-04  \n", custom_rendered)
        self.assertNotIn("NAVER D2 · 2026-12-04 ·", custom_rendered)

    def test_clairic_detail_attribution_respects_english_rendering_flag(self) -> None:
        stories = [
            _make_story(
                story_id=30,
                rank=1,
                title="Introducing Model A",
                url="https://example.com/model-a",
                category="frontier_lab",
                rank_score=4.0,
                stars=4,
                answers={
                    "ai_subject": "yes",
                    "engineering_detail": "yes",
                    "article_type": "research or model release",
                },
                clairic_detail={
                    "text": "Translated summary from source.",
                    "english_rendering": True,
                },
            ),
            _make_story(
                story_id=31,
                rank=2,
                title="Introducing Model B",
                url="https://example.com/model-b",
                category="frontier_lab",
                rank_score=3.8,
                stars=4,
                answers={
                    "ai_subject": "yes",
                    "engineering_detail": "yes",
                    "article_type": "research or model release",
                },
                clairic_detail={
                    "text": "Original English source detail.",
                    "english_rendering": False,
                },
            ),
        ]
        rendered = render_pillars_markdown(organize_pillars(_make_briefing(stories)))
        self.assertIn(
            "Source detail (Clairic, English rendering): Translated summary from source\\.",
            rendered,
        )
        self.assertIn(
            "Source detail (Clairic): Original English source detail\\.",
            rendered,
        )

    def test_conflicting_explicit_variants_do_not_roll_up(self) -> None:
        stories = [
            _make_story(
                story_id=40,
                rank=1,
                title="Introducing Qwen 4 72B",
                url="https://qwen.example.com/blog/qwen-4-72b",
                source="Qwen",
                category="frontier_lab",
                rank_score=4.2,
                stars=4,
                answers={
                    "ai_subject": "yes",
                    "engineering_detail": "yes",
                    "article_type": "research or model release",
                },
            ),
            _make_story(
                story_id=41,
                rank=2,
                title="Qwen 4 7B now available on Platform",
                url="https://platform.example.com/changelog/qwen-4-7b",
                source="Platform",
                category="engineering",
                rank_score=2.0,
                stars=2,
                answers={
                    "ai_subject": "yes",
                    "engineering_detail": "no",
                    "article_type": "announcement or event",
                },
            ),
        ]
        organized = organize_pillars(_make_briefing(stories))
        by_key = _pillars_by_key(organized)

        self.assertEqual(organized["rolled_up_count"], 0)
        self.assertEqual(
            by_key["launches_and_research"]["stories"][0]["availability_updates"], []
        )
        self.assertEqual(
            [s["id"] for s in by_key["ecosystem_updates"]["stories"]], [41]
        )

    def test_compatible_variant_rolls_up_and_skips_conflicting_sibling(self) -> None:
        stories = [
            _make_story(
                story_id=50,
                rank=1,
                title="Introducing Qwen 4 72B Instruct",
                url="https://qwen.example.com/blog/qwen-4-72b-instruct",
                source="Qwen",
                category="frontier_lab",
                rank_score=4.4,
                stars=4,
                answers={
                    "ai_subject": "yes",
                    "engineering_detail": "yes",
                    "article_type": "research or model release",
                },
            ),
            _make_story(
                story_id=51,
                rank=2,
                title="Welcome Qwen 4: Open weights for every scale",
                url="https://qwen.example.com/blog/qwen-4",
                source="Qwen",
                category="frontier_lab",
                rank_score=3.9,
                stars=4,
                answers={
                    "ai_subject": "yes",
                    "engineering_detail": "yes",
                    "article_type": "research or model release",
                },
            ),
            _make_story(
                story_id=52,
                rank=3,
                title="Qwen 4 7B now available on Platform",
                url="https://platform.example.com/changelog/qwen-4-7b",
                source="Platform",
                category="engineering",
                rank_score=2.1,
                stars=2,
                answers={
                    "ai_subject": "yes",
                    "engineering_detail": "no",
                    "article_type": "announcement or event",
                },
            ),
            _make_story(
                story_id=53,
                rank=4,
                title="Qwen 4 72B Base now available on Platform",
                url="https://platform.example.com/changelog/qwen-4-72b-base",
                source="Platform",
                category="engineering",
                rank_score=2.0,
                stars=2,
                answers={
                    "ai_subject": "yes",
                    "engineering_detail": "no",
                    "article_type": "announcement or event",
                },
            ),
        ]
        organized = organize_pillars(_make_briefing(stories))
        by_key = _pillars_by_key(organized)
        p1_by_id = {s["id"]: s for s in by_key["launches_and_research"]["stories"]}

        # Both 7B and 72B Base conflict with "Qwen 4 72B Instruct", so neither attaches to id=50;
        # both are compatible with the umbrella "Welcome Qwen 4" release (id=51).
        self.assertEqual(p1_by_id[50]["availability_updates"], [])
        self.assertEqual(
            [u["rank"] for u in p1_by_id[51]["availability_updates"]], [3, 4]
        )


if __name__ == "__main__":
    unittest.main()
