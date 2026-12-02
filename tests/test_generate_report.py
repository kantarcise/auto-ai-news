import datetime as dt
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import generate_report
from scripts.generate_report import (
    Item,
    Source,
    canonicalize_url,
    dedupe_items,
    estimate_reading_time,
    extract_text_from_html,
    filter_accessible_items,
    is_ai_related,
    is_quiet_day_roundup,
    parse_feed,
    parse_source,
    render_report,
    score_item,
)

FIXTURES = Path(__file__).parent / "fixtures"
NOW = dt.datetime(2026, 4, 25, 12, 0, tzinfo=dt.timezone.utc)


class GenerateReportTest(unittest.TestCase):
    def test_shared_astabrief_title_groups_and_preserves_both_links(self):
        title = "Open-sourcing AstaBrief, the fast report-generation model in Asta"
        syndicated = Item(
            title,
            "https://huggingface.co/blog/allenai/astabrief",
            "Hugging Face",
            4,
            published=NOW,
            category="engineering",
            rank_score=3,
        )
        original = Item(
            title,
            "https://allenai.org/blog/astabrief",
            "AI2",
            4,
            published=NOW,
            category="research",
            rank_score=2,
        )
        groups = generate_report.group_stories([syndicated, original])
        self.assertEqual(len(groups), 1)
        self.assertIs(groups[0], original)
        self.assertEqual(groups[0].related_coverage, [syndicated])
        with patch.object(
            generate_report, "check_url_accessible", return_value=(True, "")
        ):
            selected, _ = filter_accessible_items(groups, 30)
        report = render_report(selected, [], NOW)
        self.assertIn("1 story · 2 sources", report)
        self.assertIn(
            "Also published by: [Hugging Face](https://huggingface.co/blog/allenai/astabrief)",
            report,
        )
        self.assertIn("https://allenai.org/blog/astabrief", report)

    def test_grouping_preserves_versions_analysis_short_titles_and_date_gap(self):
        titles = [
            "Introducing Qwen 3.1 model for advanced coding tasks",
            "Introducing Qwen 3.2 model for advanced coding tasks",
            "Analysis of Qwen 3.1 model for advanced coding tasks",
            "Weekly AI news",
            "Weekly AI news",
            "Building local AI apps with C++ and TensorRT samples",
            "Building local AI apps with C# and TensorRT samples",
        ]
        items = [
            Item(title, f"https://example.com/{i}", "Example", 3, published=NOW)
            for i, title in enumerate(titles)
        ]
        self.assertEqual(len(generate_report.group_stories(items)), len(titles))
        title = "A detailed model release announcement about spatial intelligence"
        items = [
            Item(title, "https://example.com/a", "A", 3, published=NOW),
            Item(
                title,
                "https://example.com/b",
                "B",
                3,
                published=NOW - dt.timedelta(hours=25),
            ),
        ]
        self.assertEqual(len(generate_report.group_stories(items)), 2)
        items[1].published = None
        self.assertEqual(len(generate_report.group_stories(items)), 2)
        chain = [
            Item(
                title,
                f"https://example.com/{i}",
                "Example",
                3,
                published=NOW - dt.timedelta(hours=hours),
            )
            for i, hours in enumerate((0, 20, 40))
        ]
        self.assertEqual(len(generate_report.group_stories(chain)), 2)

    def test_group_primary_blocked_falls_back_without_dead_alternate(self):
        title = "Open-sourcing AstaBrief, the fast report-generation model in Asta"
        primary = Item(
            title,
            "https://example.com/blocked",
            "Original",
            3,
            published=NOW,
            category="research",
        )
        alternative = Item(
            title, "https://example.com/accessible", "Mirror", 3, published=NOW
        )
        groups = generate_report.group_stories([primary, alternative])
        with patch.object(
            generate_report,
            "check_url_accessible",
            side_effect=lambda url: (url.endswith("accessible"), "HTTP 403"),
        ):
            selected, skipped = filter_accessible_items(groups, 30)
        self.assertEqual(selected, [alternative])
        self.assertEqual(selected[0].related_coverage, [])
        self.assertEqual(len(skipped), 1)
        self.assertIn("HTTP 403", skipped[0][1])

    def test_report_limit_exclusions_do_not_fetch_remaining_links(self):
        items = [
            Item("AI first", "https://example.com/first", "First", 3),
            Item("AI second", "https://example.com/second", "Second", 3),
        ]
        with patch.object(
            generate_report, "check_url_accessible", return_value=(True, "")
        ) as check:
            selected, diagnostics = filter_accessible_items(items, 1)
        self.assertEqual(len(selected), 1)
        check.assert_called_once_with("https://example.com/first")
        self.assertTrue(diagnostics[0][1].startswith("Selection: report limit (1)"))

    def test_lab_bonus_beats_publisher_prior_and_sort_uses_continuous_score(self):
        published = NOW - dt.timedelta(hours=30)
        commentary = Item(
            "AI update", "https://example.com/comment", "Daily", 5, published=published
        )
        lab = Item(
            "Introducing FLUX 3",
            "https://example.com/model",
            "BFL",
            4,
            published=published - dt.timedelta(hours=1),
            category="frontier_lab",
        )
        score_item(commentary, NOW)
        score_item(lab, NOW)
        self.assertEqual(lab.story_kind, "lab_announcement")
        self.assertEqual(lab.stars, commentary.stars)
        self.assertGreater(
            generate_report.item_sort_key(lab),
            generate_report.item_sort_key(commentary),
        )

    def test_lab_identity_does_not_boost_marketing_or_unrelated_announcements(self):
        for title in (
            "Introducing OpenAI Academy",
            "OpenAI raises funding for AI models",
            "Claude customer case study",
            "Introducing a new AI pricing plan",
            "Office opening",
        ):
            item = Item(
                title, "https://example.com", "OpenAI", 4, category="frontier_lab"
            )
            score_item(item, NOW)
            self.assertEqual(item.story_kind, "other", title)
        for title in (
            "Introducing Gemini model",
            "Qwen-Image-2.1",
            "GPT-6",
            "Mistral Small 4",
            "Llama 5",
            "Atlas: A World Model for Spatial Intelligence",
            "Research on model interpretability",
        ):
            item = Item(title, "https://example.com", "Lab", 4, category="frontier_lab")
            self.assertIn(
                generate_report.classify_story(item),
                {"lab_announcement", "lab_research"},
            )
        item = Item(
            "Introducing Gemini model",
            "https://example.com",
            "Platform",
            4,
            category="engineering",
        )
        self.assertEqual(generate_report.classify_story(item), "other")

    def test_publisher_cap_groups_channels_and_failed_links_do_not_use_slots(self):
        items = [
            Item(
                f"AI {i}",
                f"https://example.com/{i}",
                "Anthropic News" if i % 2 else "Anthropic Research",
                4,
                publisher="Anthropic",
            )
            for i in range(6)
        ]
        items.append(Item("Other AI", "https://other.example.com", "Other", 4))
        with patch.object(
            generate_report,
            "check_url_accessible",
            side_effect=lambda url: (not url.endswith("/0"), "HTTP 403"),
        ) as check:
            selected, diagnostics = filter_accessible_items(items, 30)
        self.assertEqual(len(selected), 5)
        self.assertEqual(sum(item.publisher == "Anthropic" for item in selected), 4)
        self.assertFalse(
            any(call.args[0].endswith("/5") for call in check.call_args_list)
        )
        self.assertTrue(
            any(reason.startswith("Selection:") for _, reason in diagnostics)
        )
        report = render_report(selected, diagnostics, NOW)
        self.assertIn("Selection exclusions (1)", report)
        self.assertIn("Skipped sources and links (1)", report)

    def test_lab_bonus_does_not_override_freshness(self):
        source = Source(
            "Lab",
            "https://example.com",
            "https://example.com/feed",
            4,
            category="frontier_lab",
            publisher="Lab",
        )
        feed = "<rss><channel><item><title>Introducing Gemini model</title><link>https://example.com/old</link><pubDate>2026-04-01T00:00:00Z</pubDate></item></channel></rss>"
        with (
            patch.object(
                generate_report, "fetch_url", return_value=(200, source.feed_url, feed)
            ),
            patch.object(generate_report, "check_url_accessible") as check,
        ):
            selected, _ = generate_report.collect_items([source], NOW)
        self.assertEqual(selected, [])
        check.assert_not_called()

    def test_iso_dated_cards_and_brand_relevance(self):
        source = Source(
            "MiniMax",
            "https://example.com",
            "https://example.com",
            4,
            format="dated_html",
        )
        items = parse_source(
            '<a href="/blog/music"><span>2026-08-13</span><h3>MiniMax Music 3.0</h3></a><a href="/bad"><h3>Bad</h3><span>2026-99-40</span></a>',
            source,
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(
            items[0].published, dt.datetime(2026, 8, 13, tzinfo=dt.timezone.utc)
        )
        for title in (
            "Introducing FLUX 3",
            "Grok Bot",
            "Seedance 2.5",
            "Muse Spark 1.1",
        ):
            self.assertTrue(is_ai_related(Item(title, "https://example.com", "Lab", 4)))

    def test_meta_date_outside_title_anchor(self):
        source = Source(
            "Meta AI",
            "https://ai.meta.com/blog/",
            "https://ai.meta.com/blog/",
            4,
            format="meta_html",
        )
        items = parse_source(
            '<a href="https://ai.meta.com/blog/model/">Introducing Muse Spark</a><div></div><div>July 9, 2026</div><a href="https://example.com/other">Other site</a><div>July 10, 2026</div>',
            source,
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].url, "https://ai.meta.com/blog/model/")
        self.assertEqual(items[0].title, "Introducing Muse Spark")
        self.assertEqual(
            items[0].published, dt.datetime(2026, 7, 9, tzinfo=dt.timezone.utc)
        )

    def test_qwen_api_links_dates_and_schema_failures(self):
        source = Source(
            "Alibaba Qwen",
            "https://qwen.ai/research",
            "https://qwen.ai/api",
            4,
            format="qwen_api",
        )
        payload = {
            "success": True,
            "data": {
                "articles": [
                    {
                        "title": "Qwen Image",
                        "path": "image & video",
                        "extra": {"date": "2026-09-20T20:00:00+08:00"},
                    },
                    {"title": "Undated", "path": "undated", "extra": {}},
                ]
            },
        }
        items = parse_source(json.dumps(payload), source)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].url, "https://qwen.ai/blog?id=image+%26+video")
        self.assertEqual(
            items[0].published, dt.datetime(2026, 9, 20, 12, tzinfo=dt.timezone.utc)
        )
        for payload in (
            {},
            {"success": False},
            {"success": True, "data": None},
            {"success": True, "data": {"articles": []}},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                parse_source(json.dumps(payload), source)

    def test_rss_explicit_content_preserved_and_preferred_to_excerpt(self):
        source = Source("Test", "https://example.com", "https://example.com/feed", 3)
        item = parse_feed((FIXTURES / "rss_content.xml").read_text(), source)[0]
        self.assertEqual(item.summary, "A short excerpt.")
        self.assertEqual(item.content_provenance, "rss_content")
        self.assertIn("<p>", item.content)
        self.assertEqual(estimate_reading_time(item), 2)
        self.assertEqual(item.word_count, 226)
        self.assertIn("~2 min (feed content)", render_report([item], [], NOW))

    def test_atom_xhtml_html_external_and_unsupported_content(self):
        source = Source("Test", "https://example.com", "https://example.com/feed", 3)
        items = parse_feed((FIXTURES / "atom_content.xml").read_text(), source)
        self.assertEqual(items[0].summary, "Short excerpt")
        self.assertEqual(estimate_reading_time(items[0]), 1)
        self.assertEqual(items[0].word_count, 225)
        self.assertIsNone(estimate_reading_time(items[1]))
        self.assertEqual(items[1].word_count, 2)
        self.assertIn(
            "insufficient feed content", generate_report.reading_time_label(items[1])
        )
        for item in items[2:]:
            self.assertEqual(item.content, "")
            self.assertIsNone(estimate_reading_time(item))

    def test_summary_and_missing_content_have_unknown_reading_times(self):
        for summary in ("", " ".join(["word"] * 1000)):
            item = Item("AI", "https://example.com", "Test", 3, summary=summary)
            self.assertIsNone(estimate_reading_time(item))
            report = render_report([item], [], NOW)
            self.assertIn("Read time unknown", report)
            self.assertNotIn("~1 min", report)
        for count, expected in ((99, None), (100, 1), (225, 1), (226, 2)):
            item = Item(
                "AI",
                "https://example.com",
                "Test",
                3,
                content=" ".join(["word"] * count),
                content_provenance="atom_content",
            )
            self.assertEqual(estimate_reading_time(item), expected)

    def test_freshness_boundaries_and_timezone_offsets(self):
        for stamp, expected in (
            ("2026-04-23T12:00:00Z", ""),
            ("2026-04-23T14:00:00+02:00", ""),
            ("2026-04-25T12:00:00Z", ""),
            ("2026-04-23T11:59:59Z", "older than coverage window"),
            ("2026-04-25T12:00:01Z", "future publication date"),
            ("invalid", "missing or invalid publication date"),
            ("", "missing or invalid publication date"),
        ):
            with self.subTest(stamp=stamp):
                item = Item(
                    "AI news",
                    "https://example.com",
                    "Test",
                    3,
                    published=generate_report.parse_datetime(stamp),
                )
                self.assertEqual(
                    generate_report.freshness_reason(item, NOW, 48), expected
                )

    def test_collection_filters_dates_before_link_checks_and_groups_reasons(self):
        source = Source("Test", "https://example.com", "https://example.com/feed", 3)
        dates = [
            "2026-04-23T12:00:00Z",
            "2026-04-23T11:59:59Z",
            "2026-04-22T12:00:00Z",
            "invalid",
            "2026-04-25T12:00:01Z",
        ]
        feed = (
            "<rss><channel>"
            + "".join(
                f"<item><title>AI news {i}</title><link>https://example.com/{i}</link><pubDate>{date}</pubDate></item>"
                for i, date in enumerate(dates)
            )
            + "</channel></rss>"
        )
        with (
            patch.object(
                generate_report, "fetch_url", return_value=(200, source.feed_url, feed)
            ),
            patch.object(
                generate_report, "check_url_accessible", return_value=(True, "")
            ) as check,
        ):
            items, diagnostics = generate_report.collect_items([source], NOW, 48)
        self.assertEqual(len(items), 1)
        check.assert_called_once_with("https://example.com/0")
        self.assertIn(
            ("Test", "Freshness: 2 entries excluded: older than coverage window."),
            diagnostics,
        )
        self.assertIn(
            (
                "Test",
                "Freshness: 1 entries excluded: missing or invalid publication date.",
            ),
            diagnostics,
        )
        self.assertIn(
            ("Test", "Freshness: 1 entries excluded: future publication date."),
            diagnostics,
        )
        with (
            patch.object(
                generate_report, "fetch_url", return_value=(200, source.feed_url, feed)
            ),
            patch.object(
                generate_report, "check_url_accessible", return_value=(True, "")
            ),
        ):
            wider, _ = generate_report.collect_items([source], NOW)
        self.assertEqual(len(wider), 3)

    def test_stale_feed_empty_report_and_separate_diagnostics(self):
        source = Source("Old", "https://example.com", "https://example.com/feed", 3)
        feed = "<rss><channel><item><title>AI news</title><link>https://example.com/old</link><pubDate>2026-04-01T00:00:00Z</pubDate></item></channel></rss>"
        with (
            patch.object(
                generate_report, "fetch_url", return_value=(200, source.feed_url, feed)
            ),
            patch.object(generate_report, "check_url_accessible") as check,
        ):
            items, diagnostics = generate_report.collect_items([source], NOW)
        check.assert_not_called()
        self.assertEqual(items, [])
        self.assertIn(
            ("Old", "Freshness: no dated entries within the coverage window."),
            diagnostics,
        )
        report = render_report(items, diagnostics + [("Broken", "Network error")], NOW)
        self.assertIn("0 stories · 0 sources", report)
        self.assertIn("Coverage: last 72 hours", report)
        self.assertIn("Freshness exclusions (2 source diagnostics)", report)
        self.assertIn("Skipped sources and links (1)", report)
        self.assertIn(
            "No accessible AI-related articles found within the coverage window.",
            report,
        )

    def test_positive_window_cli_validation(self):
        self.assertEqual(generate_report.parse_args([]).lookback_hours, 72)
        self.assertEqual(
            generate_report.parse_args(["--lookback-hours", "48"]).lookback_hours, 48
        )
        import contextlib
        import io

        for value in ("0", "-1", "abc"):
            with (
                self.subTest(value=value),
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                generate_report.parse_args(["--lookback-hours", value])
        with self.assertRaises(ValueError):
            generate_report.collect_items([], NOW, 0)

    def test_engineering_and_korean_ai_headlines_are_relevant(self):
        for title in (
            "Building an agentic development platform",
            "Lessons from software factories",
            "The software factory workflow",
            "Spatial intelligence for developers",
            "인공지능 서비스 개발",
        ):
            with self.subTest(title=title):
                self.assertTrue(
                    is_ai_related(Item(title, "https://example.com", "Engineering", 3))
                )
        self.assertFalse(
            is_ai_related(
                Item(
                    "Improving database backups",
                    "https://example.com",
                    "Engineering",
                    3,
                )
            )
        )

    def test_world_labs_title_and_date_card(self):
        source = Source(
            "World Labs",
            "https://example.com",
            "https://example.com/blog",
            4,
            format="dated_html",
        )
        items = parse_source(
            '<a href="/blog/atlas"><h3>Atlas: A World Model for Spatial Intelligence</h3><span>September 1, 2026</span></a>',
            source,
        )
        self.assertEqual(
            items[0].title, "Atlas: A World Model for Spatial Intelligence"
        )
        self.assertEqual(
            items[0].published, dt.datetime(2026, 9, 1, tzinfo=dt.timezone.utc)
        )

    def test_quiet_day_filter_is_scoped_to_publisher_and_exact_title(self):
        for source, title in (
            ("Latent Space", "[AINews] not much happened today"),
            ("smol.ai", "  Not Much Happened Today.  "),
            ("Latent Space", "[AINews]\nnot much happened today!"),
        ):
            with self.subTest(source=source, title=title):
                self.assertTrue(
                    is_quiet_day_roundup(Item(title, "https://example.com", source, 5))
                )
        for source, title in (
            ("Simon Willison", "Not much happened today"),
            (
                "Latent Space",
                "Why ‘not much happened today’ misses important AI research",
            ),
            ("smol.ai", "A new AI model launched today"),
        ):
            with self.subTest(source=source, title=title):
                self.assertFalse(
                    is_quiet_day_roundup(Item(title, "https://example.com", source, 5))
                )

    def test_collection_skips_quiet_day_before_link_checks_and_reports_reason(self):
        source = Source(
            "Latent Space", "https://example.com", "https://example.com/feed", 5
        )
        feed = """<rss><channel>
        <item><title>[AINews] not much happened today</title><pubDate>Sat, 25 Apr 2026 12:00:00 GMT</pubDate><link>https://example.com/quiet</link>
        <description>A substantial recap about AI models and agents.</description></item>
        <item><title>New AI model</title><pubDate>Sat, 25 Apr 2026 12:00:00 GMT</pubDate><link>https://example.com/model</link></item>
        </channel></rss>"""
        with (
            patch.object(
                generate_report, "fetch_url", return_value=(200, source.feed_url, feed)
            ),
            patch.object(
                generate_report, "check_url_accessible", return_value=(True, "")
            ) as check,
        ):
            items, skipped = generate_report.collect_items([source], NOW)
        self.assertEqual([item.title for item in items], ["New AI model"])
        check.assert_called_once_with("https://example.com/model")
        self.assertEqual(
            skipped,
            [
                (
                    "Latent Space: [AINews] not much happened today",
                    "Quiet-day roundup excluded by title policy.",
                )
            ],
        )

    def test_parse_dated_html_news_and_research_cards(self):
        source = Source(
            "DeepSeek",
            "https://example.com",
            "https://example.com/news",
            4,
            format="dated_html",
        )
        content = """<a href="/news/model"><span>News September 10, 2026</span>
        <h3>DeepSeek model &amp; research</h3><p>Summary</p></a>
        <a href="https://arxiv.org/abs/1234"><span>June 24, 2026</span>
        <span class="ds-research-title">Inference research</span></a>
        <a href="/nav"><h3>Navigation</h3></a>"""
        items = parse_source(content, source)
        self.assertEqual(
            [item.title for item in items],
            ["DeepSeek model & research", "Inference research"],
        )
        self.assertEqual(
            items[0].published, dt.datetime(2026, 9, 10, tzinfo=dt.timezone.utc)
        )
        self.assertEqual(items[1].url, "https://arxiv.org/abs/1234")

    def test_parse_anthropic_card_and_detect_layout_failure(self):
        source = Source(
            "Anthropic",
            "https://example.com",
            "https://example.com",
            4,
            format="dated_html",
        )
        items = parse_source(
            '<a href="/research/claude"><time>Oct 1, 2026</time>'
            '<span class="PublicationList__title">Claude science</span></a>',
            source,
        )
        self.assertEqual(items[0].title, "Claude science")
        self.assertEqual(
            items[0].published, dt.datetime(2026, 10, 1, tzinfo=dt.timezone.utc)
        )
        with self.assertRaisesRegex(ValueError, "no recognized article cards"):
            parse_source('<a href="/other">Oct 1, 2026</a>', source)

    def test_parse_dated_html_sibling_card_layouts(self):
        source = Source(
            "Lab",
            "https://example.com",
            "https://example.com/news",
            4,
            format="dated_html",
        )
        content = """
        <article>
          <header><p><a href="/news/announcements">Announcements</a></p><time>Nov 9, 2026</time></header>
          <a href="/news/model-release"><h3>Introducing Model X</h3></a>
        </article>
        <article>
          <header><p><a href="/engineering">Engineering</a></p><time>Nov 25, 2026</time></header>
          <h3><a href="/research/rust-api">Migrating our API to Rust</a></h3>
        </article>
        <li>
          <time dateTime="2026-09-21">Sep 21, 2026</time>
          <h2>Introducing Grok 4.7</h2>
          <a href="/news/grok-4-7">Read post</a>
        </li>
        <li>
          <time>Sep 1, 2026</time><time>Sep 2, 2026</time>
          <a href="/news/ambiguous"><h3>Two dates ignored</h3></a>
        </li>
        <li>
          <a href="/news/single-anchor"><time>Oct 5, 2026</time><h3>Single anchor card</h3></a>
        </li>
        """
        items = parse_source(content, source)
        self.assertEqual(
            [(item.title, item.url, item.published) for item in items],
            [
                (
                    "Introducing Model X",
                    "/news/model-release",
                    dt.datetime(2026, 11, 9, tzinfo=dt.timezone.utc),
                ),
                (
                    "Migrating our API to Rust",
                    "/research/rust-api",
                    dt.datetime(2026, 11, 25, tzinfo=dt.timezone.utc),
                ),
                (
                    "Introducing Grok 4.7",
                    "/news/grok-4-7",
                    dt.datetime(2026, 9, 21, tzinfo=dt.timezone.utc),
                ),
                (
                    "Single anchor card",
                    "/news/single-anchor",
                    dt.datetime(2026, 10, 5, tzinfo=dt.timezone.utc),
                ),
            ],
        )

    def test_fetch_url_decompresses_gzip_and_enforces_size_limit(self):
        import gzip
        from unittest.mock import MagicMock

        xml = b'<?xml version="1.0"?><rss><channel><title>DeepMind</title></channel></rss>'
        compressed = gzip.compress(xml)

        response = MagicMock()
        response.status = 200
        response.geturl.return_value = "https://deepmind.google/blog/rss.xml"
        response.read.return_value = compressed
        response.headers.get.return_value = "gzip"
        response.headers.get_content_charset.return_value = "utf-8"
        response.__enter__.return_value = response

        with patch.object(
            generate_report.urllib.request, "urlopen", return_value=response
        ):
            status, url, body = generate_report.fetch_url(
                "https://deepmind.google/blog/rss.xml"
            )
        self.assertEqual(status, 200)
        self.assertEqual(url, "https://deepmind.google/blog/rss.xml")
        self.assertIn("<title>DeepMind</title>", body)

        with self.assertRaisesRegex(ValueError, "size limit"):
            generate_report.decompress_gzip(compressed, limit=16)

    def test_fetch_url_handles_gzip_errors_magic_bytes_and_size_cap(self):
        import gzip
        from unittest.mock import MagicMock

        xml = b'<?xml version="1.0"?><rss><channel><item><title>AI</title></item></channel></rss>'
        compressed = gzip.compress(xml)

        def make_response(payload: bytes, encoding: str = ""):
            resp = MagicMock()
            resp.status = 200
            resp.geturl.return_value = "https://example.com/feed.xml"
            resp.read.return_value = payload
            resp.headers.get.return_value = encoding
            resp.headers.get_content_charset.return_value = "utf-8"
            resp.__enter__.return_value = resp
            return resp

        # Valid gzip via magic bytes even without Content-Encoding header.
        with patch.object(
            generate_report.urllib.request,
            "urlopen",
            return_value=make_response(compressed, ""),
        ):
            _, _, body = generate_report.fetch_url("https://example.com/feed.xml")
        self.assertIn("<title>AI</title>", body)

        # Corrupt gzip with Content-Encoding: gzip raises ValueError so collect_items skips it.
        source = Source("BadGzip", "https://example.com", "https://example.com/feed", 3)
        for bad_payload in (
            b"not gzip",
            compressed[:14],
            compressed[:-4] + b"\xff\xff\xff\xff",
        ):
            with patch.object(
                generate_report.urllib.request,
                "urlopen",
                return_value=make_response(bad_payload, "gzip"),
            ):
                items, diagnostics = generate_report.collect_items([source], NOW)
            self.assertEqual(items, [])
            self.assertEqual(diagnostics, [("BadGzip", "Invalid gzip response.")])

    def test_parse_dated_html_edge_cases(self):
        source = Source(
            "Lab",
            "https://example.com",
            "https://example.com/news",
            4,
            format="dated_html",
        )
        content = """
        <article>
          <time datetime="2026-09-21T15:30:00Z">Sep 21, 2026</time>
          <ul><li>Unclosed tag</ul>
          <h3><a href="/news/iso-time">ISO timestamp card</a></h3>
        </article>
        <ul>
          <li><time>Oct 1, 2026</time><h3><a href="/news/implicit-1">Implicit one</a></h3>
          <li><time>Oct 2, 2026</time><span class="card-title"><span>Badge</span> Nested title</span><a href="/news/implicit-2">Read</a>
        </ul>
        <article>
          <time>Oct 3, 2026</time>
          <h3><a href="#section">Fragment ignored</a></h3>
        </article>
        <a href="/news/wrapped">
          <article><time>Oct 4, 2026</time><h3>Wrapped once</h3></article>
        </a>
        """
        items = parse_source(content, source)
        self.assertEqual(
            [(item.title, item.url, item.published) for item in items],
            [
                (
                    "ISO timestamp card",
                    "/news/iso-time",
                    dt.datetime(2026, 9, 21, 15, 30, tzinfo=dt.timezone.utc),
                ),
                (
                    "Implicit one",
                    "/news/implicit-1",
                    dt.datetime(2026, 10, 1, tzinfo=dt.timezone.utc),
                ),
                (
                    "Badge Nested title",
                    "/news/implicit-2",
                    dt.datetime(2026, 10, 2, tzinfo=dt.timezone.utc),
                ),
                (
                    "Wrapped once",
                    "/news/wrapped",
                    dt.datetime(2026, 10, 4, tzinfo=dt.timezone.utc),
                ),
            ],
        )

    def test_parse_zai_release_notes(self):
        source = Source(
            "Z.ai / GLM",
            "https://docs.z.ai/release-notes/new-released",
            "https://docs.z.ai/release-notes/new-released.md",
            4,
            format="zai_release_notes",
        )
        markdown = """# New Released

## Models

**2026-08-26**

GLM-5.3-Flash

* ![Banner](https://docs.z.ai/images/banner.png) Native visual capabilities. Learn more in our [documentation](/guides/vlm/glm-5.3-flash.md#overview).\\*

**2026-99-40**

Invalid Date Model

* Should be skipped.

**2026-08-18**

**GLM-5.3**

* -50% latency and **stronger** coding with no explicit doc link.

**2026-08-18**

GLM-5.3

* Follow-up note with same title and date.

---
Built with [Mintlify](https://mintlify.com)
"""
        items = parse_source(markdown, source)
        self.assertEqual(
            [(item.title, item.url, item.published) for item in items],
            [
                (
                    "GLM-5.3-Flash",
                    "https://docs.z.ai/guides/vlm/glm-5.3-flash#overview",
                    dt.datetime(2026, 8, 26, tzinfo=dt.timezone.utc),
                ),
                (
                    "GLM-5.3",
                    "https://docs.z.ai/release-notes/new-released?entry=2026-08-18-glm-5-3#glm-5-3",
                    dt.datetime(2026, 8, 18, tzinfo=dt.timezone.utc),
                ),
                (
                    "GLM-5.3",
                    "https://docs.z.ai/release-notes/new-released?entry=2026-08-18-glm-5-3-2#glm-5-3",
                    dt.datetime(2026, 8, 18, tzinfo=dt.timezone.utc),
                ),
            ],
        )
        # Fallback URLs remain distinct after canonicalization (not collapsed by fragment stripping).
        self.assertNotEqual(
            canonicalize_url(items[1].url), canonicalize_url(items[2].url)
        )
        self.assertIn("Native visual capabilities", items[0].summary)
        self.assertNotIn("Banner", items[0].summary)
        self.assertIn("-50% latency and **stronger** coding", items[1].summary)
        self.assertNotIn("Mintlify", items[2].summary)
        with self.assertRaisesRegex(ValueError, "no recognized dated entries"):
            parse_source("# New Released\nNo dated sections here.", source)

    def test_parse_kimi_blog_jsonld_bounded_and_skips_undated(self):
        import http.client

        source = Source(
            "Moonshot / Kimi",
            "https://www.kimi.ai/blog/",
            "https://www.kimi.ai/blog/",
            4,
            format="kimi_blog",
        )
        listing = """
        <!-- <a href="/blog/commented-out">Ignored</a> -->
        <script>const s = '<a href="/blog/in-script">Ignored</a>';</script>
        <a href="/blog/">All posts</a>
        <a data-href="/blog/data-only">Ignored</a>
        <a href="https://www.kimi.ai/blog/kimi-k3-1-pro?ref=home#top">Kimi K3.1 Pro</a>
        <a href="/blog/kimi-k3-1-pro">Duplicate link</a>
        <a href="/blog/flaky-post">Flaky</a>
        <a href="/blog/bad-id-post">Bad ID</a>
        <a href="/blog/dated-pub">Published</a>
        <a href="/blog/status-404">Missing</a>
        <a href="/blog/sixth-post">Sixth</a>
        """
        pages = {
            "https://www.kimi.ai/blog/kimi-k3-1-pro": (
                '<script type="application/ld+json">{bad json</script>'
                '<script type="application/ld+json; charset=utf-8">'
                '{"@context":"https://schema.org","@graph":['
                '{"@type":{"nested":"bad"},"headline":"Unhashable"},'
                '{"@type":"Article","headline":"Incomplete stub"},'
                '{"@type":"Article","headline":"Kimi K3.1 Pro Tech Blog",'
                '"description":"Open-weight reasoning model.",'
                '"mainEntityOfPage":{"@id":"https://www.kimi.ai/blog/kimi-k3-1-pro"},'
                '"datePublished":"   ","dateModified":"2026-10-24"}]}'
                "</script>"
            ),
            "https://www.kimi.ai/blog/bad-id-post": (
                '<script type="application/ld+json">'
                '{"@type":"Article","headline":"Kimi Safe URL",'
                '"mainEntityOfPage":{"@id":"javascript://www.kimi.ai/%0aalert(1)"},'
                '"datePublished":"2026-10-25"}'
                "</script>"
            ),
            "https://www.kimi.ai/blog/dated-pub": (
                '<script type="application/ld+json">'
                '{"@type":"BlogPosting","headline":"Kimi Published",'
                '"mainEntityOfPage":{"@id":"https://www.kimi.ai/blog/"},'
                '"datePublished":"2026-11-01","dateModified":"2026-11-05"}'
                "</script>"
            ),
        }
        fetched: list[str] = []

        def fake_fetch(url: str):
            fetched.append(url)
            if url.endswith("/flaky-post"):
                raise http.client.IncompleteRead(b"partial")
            if url.endswith("/status-404"):
                return 404, url, ""
            return 200, url, pages[url]

        # Patching generate_report.fetch_url works through parse_source (no import-time binding).
        with patch.object(generate_report, "fetch_url", side_effect=fake_fetch):
            items = parse_source(listing, source)

        self.assertEqual(
            fetched,
            [
                "https://www.kimi.ai/blog/kimi-k3-1-pro",
                "https://www.kimi.ai/blog/flaky-post",
                "https://www.kimi.ai/blog/bad-id-post",
                "https://www.kimi.ai/blog/dated-pub",
                "https://www.kimi.ai/blog/status-404",
            ],
        )
        self.assertEqual(
            [(item.title, item.url, item.published) for item in items],
            [
                (
                    "Kimi K3.1 Pro Tech Blog",
                    "https://www.kimi.ai/blog/kimi-k3-1-pro",
                    dt.datetime(2026, 10, 24, tzinfo=dt.timezone.utc),
                ),
                (
                    "Kimi Safe URL",
                    "https://www.kimi.ai/blog/bad-id-post",
                    dt.datetime(2026, 10, 25, tzinfo=dt.timezone.utc),
                ),
                (
                    "Kimi Published",
                    "https://www.kimi.ai/blog/dated-pub",
                    dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc),
                ),
            ],
        )
        self.assertEqual(items[0].summary, "Open-weight reasoning model.")
        with self.assertRaisesRegex(ValueError, "no recognized dated articles"):
            generate_report.parse_kimi_blog(
                '<a href="/blog/undated-post">Undated</a>',
                source,
                fetch=lambda url: (
                    200,
                    url,
                    '<script type="application/ld+json">{"@type":"Article","headline":"No date"}</script>',
                ),
            )

    def test_canonicalize_url_removes_tracking_and_fragments(self):
        url = "HTTPS://Example.com/story/?utm_source=x&keep=1#comments"
        self.assertEqual(canonicalize_url(url), "https://example.com/story?keep=1")

    def test_parse_rss_and_filter_ai_items(self):
        source = Source("Example", "https://example.com", "https://example.com/feed", 3)
        items = parse_feed((FIXTURES / "rss.xml").read_text(encoding="utf-8"), source)

        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].title, "New AI model improves code generation")
        self.assertTrue(is_ai_related(items[0]))
        self.assertFalse(is_ai_related(items[1]))

    def test_parse_atom_feed(self):
        source = Source(
            "Example Atom", "https://example.com", "https://example.com/feed", 3
        )
        items = parse_feed((FIXTURES / "atom.xml").read_text(encoding="utf-8"), source)

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].url, "https://example.com/frontier-llm/")
        self.assertEqual(
            items[0].published, dt.datetime(2026, 4, 25, 8, 0, tzinfo=dt.timezone.utc)
        )

    def test_dedupe_keeps_highest_ranked_item(self):
        source = Source("Example", "https://example.com", "https://example.com/feed", 3)
        items = parse_feed((FIXTURES / "rss.xml").read_text(encoding="utf-8"), source)
        first = items[0]
        first.canonical_url = canonicalize_url(first.url)
        first.stars = 2
        duplicate = parse_feed(
            (FIXTURES / "rss.xml").read_text(encoding="utf-8"), source
        )[0]
        duplicate.url = "https://example.com/ai-code/"
        duplicate.canonical_url = canonicalize_url(duplicate.url)
        duplicate.stars = 5

        deduped = dedupe_items([first, duplicate])

        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0].stars, 5)

    def test_extract_text_and_reading_time(self):
        source = Source("Example", "https://example.com", "https://example.com/feed", 3)
        item = parse_feed((FIXTURES / "rss.xml").read_text(encoding="utf-8"), source)[0]
        article_html = (FIXTURES / "article.html").read_text(encoding="utf-8")

        self.assertIn(
            "Artificial intelligence systems", extract_text_from_html(article_html)
        )
        self.assertIsNone(estimate_reading_time(item))
        self.assertEqual(item.word_count, 0)

    def test_score_is_bounded_to_five_stars(self):
        source = Source(
            "High Priority", "https://example.com", "https://example.com/feed", 5
        )
        item = parse_feed((FIXTURES / "rss.xml").read_text(encoding="utf-8"), source)[0]
        item.source_priority = 5

        self.assertEqual(score_item(item, NOW), 5)

    def test_render_report_contains_links_and_skipped_sources(self):
        source = Source("Example", "https://example.com", "https://example.com/feed", 3)
        item = parse_feed((FIXTURES / "rss.xml").read_text(encoding="utf-8"), source)[0]
        item.canonical_url = canonicalize_url(item.url)
        item.read_minutes = 2
        item.stars = 4
        report = render_report([item], [("Blocked", "HTTP 403 from source.")], NOW)

        self.assertIn(
            "[New AI model improves code generation](https://example.com/ai-code?utm_source=test#section)",
            report,
        )
        self.assertIn("HTTP 403 from source\\.", report)
        self.assertIn("1 story · 1 source", report)
        self.assertIn("★★★★☆ · Example · 2026-04-25 · ~2 min (feed content)", report)
        self.assertIn("<summary>Skipped sources and links (1)</summary>", report)
        self.assertIn("This report was generated automatically by auto-ai-news", report)
        self.assertIn("original articles, titles, and linked content belong", report)

    def test_render_report_escapes_external_text_and_link_destinations(self):
        item = Item(
            "[AINews] *AI* | <b>model</b> \\ notes\nnext",
            "https://example.com/a_(b)?q=two words&keep=1",
            "Source_One",
            3,
        )
        report = render_report([item], [("<script>bad</script>", "*timeout*")], NOW)

        self.assertIn(
            r"\[AINews\] \*AI\* \| &lt;b&gt;model&lt;/b&gt; \\ notes next", report
        )
        self.assertIn("(https://example.com/a_%28b%29?q=two%20words&keep=1)", report)
        self.assertIn(r"Source\_One · Date unknown", report)
        self.assertIn(r"&lt;script&gt;bad&lt;/script&gt;**: \*timeout\*", report)

    def test_render_report_empty_state_and_balanced_details(self):
        report = render_report([], [], NOW)

        self.assertIn("0 stories · 0 sources", report)
        self.assertIn(
            "No accessible AI-related articles found within the coverage window.",
            report,
        )
        self.assertIn(
            "<summary>Skipped sources and links (0)</summary>\n\n- None.", report
        )
        self.assertEqual(report.count("<details>"), 5)
        self.assertEqual(report.count("</details>"), 5)
        self.assertLess(report.index("## Source policy"), report.rindex("</details>"))

    def test_render_report_keeps_double_digit_metadata_inside_list(self):
        items = [
            Item(f"Article {index}", f"https://example.com/{index}", "Example", 3)
            for index in range(12)
        ]
        report = render_report(items, [], NOW)

        self.assertIn("12 stories · 1 source", report)
        self.assertIn("10. **[Article 9](https://example.com/9)**  \n    ★☆☆☆☆", report)
        self.assertLess(report.index("[Article 0]"), report.index("[Article 11]"))

    def test_filter_accessible_items_reports_failed_links(self):
        source = Source("Example", "https://example.com", "https://example.com/feed", 3)
        items = parse_feed((FIXTURES / "rss.xml").read_text(encoding="utf-8"), source)
        old_check = generate_report.check_url_accessible
        try:
            generate_report.check_url_accessible = lambda url: (
                url.endswith("/garden"),
                "HTTP 404.",
            )
            accessible, failures = filter_accessible_items(items, 5)
        finally:
            generate_report.check_url_accessible = old_check

        self.assertEqual(
            [item.title for item in accessible], ["Gardening notes for spring"]
        )
        self.assertEqual(len(failures), 1)
        self.assertIn("New AI model improves code generation", failures[0][0])
        self.assertEqual(failures[0][1], "HTTP 404.")


if __name__ == "__main__":
    unittest.main()
