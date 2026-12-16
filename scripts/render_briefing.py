"""Assemble the v2 daily AI news briefing from briefing.json and Wave 1 modules."""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import html
import json
import os
import re
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from scripts import (
    briefing_layout,
    briefing_schema,
    daily_insights,
    daily_pulse,
    reading_time,
    title_gloss,
    weekly_vitals,
)
from scripts.cloudflare_assessment import NoRedirect
from scripts.generate_report import (
    canonicalize_url,
    markdown_escape,
    markdown_link,
)
from scripts.publication_history import receipt_comment

VALID_LAYOUTS = frozenset({"pillars", "flat"})
VALID_TOGGLES = frozenset({"on", "off"})

_STORY_HEADING_RE = re.compile(r"^\s*(\d+)\.\s+\*\*\[.*?\]\((https?://[^)\s]+)\)\*\*")
_CLAIRIC_LINE_RE = re.compile(
    r"^\s*Source detail \(Clairic(?:, (?P<eng>English rendering))?\)\s*·\s*(?P<text>.+?)\s*$"
)
_ESCAPED_MD_RE = re.compile(r"\\([\\`*_{}\[\]()#+.!|~>\-])")


def _markdown_unescape(value: str) -> str:
    return html.unescape(_ESCAPED_MD_RE.sub(r"\1", value))


def _parse_utc(timestamp: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"Timestamp must be timezone-aware: {timestamp}")
    return parsed.astimezone(dt.UTC)


def extract_clairic_details_from_report(report_text: str) -> dict[str, dict[str, Any]]:
    """Extract Clairic details keyed by canonical story URL from a flat report."""
    details: dict[str, dict[str, Any]] = {}
    current_url: str | None = None
    in_new_articles = False

    for raw_line in report_text.splitlines():
        stripped = raw_line.strip()
        if stripped == "## New articles":
            in_new_articles = True
            current_url = None
            continue
        if in_new_articles and stripped.startswith("## "):
            break
        if not in_new_articles:
            continue

        heading_match = _STORY_HEADING_RE.match(raw_line)
        if heading_match:
            try:
                current_url = canonicalize_url(heading_match.group(2))
            except ValueError:
                current_url = None
            continue

        if current_url is None:
            continue
        clairic_match = _CLAIRIC_LINE_RE.match(raw_line)
        if clairic_match:
            english_rendering = bool(clairic_match.group("eng"))
            raw_text = clairic_match.group("text").strip()
            if (
                not english_rendering
                and raw_text.startswith("“")
                and raw_text.endswith("”")
            ):
                raw_text = raw_text[1:-1]
            text = _markdown_unescape(raw_text).strip()
            if text:
                details[current_url] = {
                    "text": text,
                    "english_rendering": english_rendering,
                }
            current_url = None

    return details


def merge_clairic_from_report(
    briefing: dict[str, Any], report_text: str
) -> tuple[dict[str, Any], int]:
    """Return a copy of briefing populated with Clairic details parsed from a flat report."""
    updated = copy.deepcopy(briefing)
    extracted = extract_clairic_details_from_report(report_text)
    merged = 0
    for story in updated["stories"]:
        if story.get("clairic_detail") is not None:
            continue
        detail = extracted.get(story["canonical_url"])
        if detail is not None:
            story["clairic_detail"] = detail
            merged += 1
    return updated, merged


def _default_gloss_translator() -> Callable[[str], str | None] | None:
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{32}", account) or not re.fullmatch(
        r"[\x21-\x7e]+", token
    ):
        return None
    opener = urllib.request.build_opener(NoRedirect())
    return lambda title: title_gloss.request_title_gloss(opener, account, token, title)


def _render_flat_stories_markdown(briefing: dict[str, Any]) -> str:
    stories = briefing["stories"]
    if not stories:
        return (
            "## New articles\n\n"
            "_No new qualifying AI articles were found in this coverage window._"
        )

    lines = ["## New articles", ""]
    for idx, story in enumerate(stories, start=1):
        title_link = f"**{markdown_link(story['title'], story['url'])}**"
        gloss = story.get("title_gloss")
        if isinstance(gloss, str) and gloss.strip():
            title_link = f"{title_link} _(English: {markdown_escape(gloss.strip())})_"
        lines.append(f"{idx}. {title_link}  ")

        stars = "★" * story["stars"] + "☆" * (5 - story["stars"])
        published = story.get("published")
        date_label = published[:10] if isinstance(published, str) else "Date unknown"
        meta_parts = [
            stars,
            markdown_escape(story["source"]),
            date_label,
        ]
        read_label = reading_time.format_read_time(story)
        if read_label:
            meta_parts.append(read_label)

        sub_lines: list[str] = ["   " + " · ".join(meta_parts)]

        alternates = story.get("alternate_coverage") or []
        if alternates:
            alt_links = ", ".join(
                markdown_link(alt["source"], alt["url"]) for alt in alternates
            )
            sub_lines.append(f"   Also published by: {alt_links}")

        clairic = story.get("clairic_detail")
        if isinstance(clairic, dict) and clairic.get("text"):
            if clairic.get("english_rendering"):
                label = "Source detail (Clairic, English rendering)"
                detail_text = markdown_escape(clairic["text"])
            else:
                label = "Source detail (Clairic)"
                detail_text = f"“{markdown_escape(clairic['text'])}”"
            sub_lines.append(f"   {label}: {detail_text}")

        for i, sub in enumerate(sub_lines):
            suffix = "  " if i < len(sub_lines) - 1 else ""
            lines.append(sub + suffix)
        lines.append("")

    return "\n".join(lines).rstrip()


def _release_tag_url(date: str) -> str:
    return f"https://github.com/kantarcise/auto-ai-news/releases/tag/daily-{date}"


def _render_catch_up_markdown(briefing: dict[str, Any]) -> str:
    catch_up = briefing.get("catch_up") or []
    if not catch_up:
        return ""
    lines = [
        "<details>",
        (
            f"<summary>Previously included — catch up ({len(catch_up)} "
            f"{'story' if len(catch_up) == 1 else 'stories'})</summary>"
        ),
        "",
    ]
    for entry in catch_up:
        link = markdown_link(entry["title"], entry["url"])
        source = markdown_escape(entry["source"])
        prev_date = entry["previous_report_date"]
        earlier_report = markdown_link(prev_date, _release_tag_url(prev_date))
        lines.append(f"- {link} · {source} · Last included: {earlier_report}")
    lines.append("")
    lines.append("</details>")
    return "\n".join(lines)


def _render_previous_reports_markdown(briefing: dict[str, Any]) -> str:
    previous_dates = briefing.get("previous_report_dates") or []
    if not previous_dates and not briefing.get("history_enabled"):
        return ""
    dates = sorted(set(previous_dates), reverse=True)[:14]
    lines = [
        "<details>",
        "<summary>Previous daily reports</summary>",
        "",
        "Missed a few days? Read up to 14 earlier reports below, newest first. Dates are in UTC.",
        "",
    ]
    for date in dates:
        lines.append(f"- {markdown_link(date, _release_tag_url(date))}")
    if not dates:
        lines.append("- No earlier reports recorded.")
    lines.extend(
        [
            "",
            markdown_link(
                "View full report history",
                "https://github.com/kantarcise/auto-ai-news/releases",
            ),
            "",
            "</details>",
        ]
    )
    return "\n".join(lines)


def _selection_disclosure(briefing: dict[str, Any]) -> str:
    selection = briefing["selection"]
    if selection == "model-assisted":
        model = briefing.get("model") or "@cf/cloudflare/clef"
        policy = briefing.get("policy") or "content-shadow-v1"
        model_label = model.rsplit("/", 1)[-1].capitalize()
        return (
            f"Selection uses Cloudflare {markdown_escape(model_label)} with the "
            f"{markdown_escape(policy)} policy. Model AI-subject answers determine "
            "admission, with baseline fallback for insufficient or limited negative "
            "evidence. Original feed-derived scores and star buckets remain unchanged."
        )
    if selection == "rules-fallback":
        return (
            "Model selection was unavailable for this run; this entire report uses the "
            "deterministic rules baseline fallback."
        )
    return (
        "Selection uses the deterministic rules-only baseline without hosted model "
        "inference."
    )


def _render_diagnostics_and_policy(
    briefing: dict[str, Any],
    rt_stats: dict[str, int],
    *,
    layout: str,
) -> str:
    diagnostics = briefing.get("diagnostics") or []
    lines = [
        "<details>",
        "<summary>Report diagnostics, methodology &amp; source policy</summary>",
        "",
    ]

    if briefing["stories"]:
        lines.append(
            "**Reading-time coverage:** "
            f"{rt_stats['feed']} feed · "
            f"{rt_stats['extracted']} extracted body · "
            f"{rt_stats['partial']} partial body · "
            f"{rt_stats['unavailable']} unavailable (omitted from cards)."
        )
        lines.append("")

    if diagnostics:
        lines.append("### Source diagnostics")
        lines.append("")
        for diag in diagnostics:
            source = markdown_escape(diag["source"])
            message = markdown_escape(diag["message"])
            lines.append(f"- **{source}:** {message}")
        lines.append("")

    lines.extend(
        [
            "### Methodology & source policy",
            "",
            (
                "This report was generated automatically by auto-ai-news, a project built "
                "with AI assistance. auto-ai-news is an aggregator: original articles, "
                "titles, and linked content belong to their respective sources and authors."
            ),
            "",
            (
                "Ratings range from 1 to 5 stars and indicate heuristic rank, not editorial "
                "quality. Daily Pulse classifications are transparent heuristic counts, not "
                "editorial grades. Reading times use 225 words/min (100-word minimum) from "
                "feed content or captured article bodies; partial bodies are marked with `+`. "
                "Publication dates are UTC."
            ),
            "",
            _selection_disclosure(briefing),
            "",
            (
                f"Layout mode: `{markdown_escape(layout)}`. Freshness, publication history, "
                "attribution, link checks, grouping, and publisher limits remain enforced."
            ),
            "",
            "</details>",
        ]
    )
    return "\n".join(lines)


def _collect_receipt_urls(
    briefing: dict[str, Any], organized: dict[str, Any] | None
) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()

    def _add(url: str) -> None:
        canonical = canonicalize_url(url)
        if canonical not in seen:
            seen.add(canonical)
            urls.append(canonical)

    for url in briefing.get("receipt_urls") or []:
        _add(url)
    if organized is not None:
        for url in organized.get("receipt_urls") or []:
            _add(url)
    for story in briefing["stories"]:
        _add(story["canonical_url"])
        for alt in story.get("alternate_coverage") or []:
            _add(alt["url"])
    return sorted(urls)


def render_briefing(
    briefing: dict[str, Any],
    *,
    layout: str = "pillars",
    enable_insights: bool = True,
    enable_vitals: bool = True,
    enable_title_gloss: bool = True,
    history_records: Any = None,
    insights_request_fn: Callable[[str], str | None] | None = None,
    gloss_translate_fn: Callable[[str], str | None] | None = None,
    clairic_report_text: str | None = None,
    flat_fallback_report: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Render a complete v2 (or flat) daily AI news Markdown report from briefing.json."""
    if layout not in VALID_LAYOUTS:
        raise ValueError(f"Unsupported layout: {layout!r}")

    validated = briefing_schema.validate_briefing(briefing)
    working = copy.deepcopy(validated)

    clairic_merged = 0
    if clairic_report_text:
        working, clairic_merged = merge_clairic_from_report(
            working, clairic_report_text
        )

    # Preserve supplied flat Markdown for every minimal briefing (where no structured
    # stories/diagnostics were captured, e.g. rules-only or fallback/validation-error
    # minimal briefings) so a valid report is never overwritten with zero stories.
    if flat_fallback_report is not None and working.get("minimal") is True:
        status = {
            "layout": layout,
            "selection": working["selection"],
            "story_count": 0,
            "used_flat_fallback_report": True,
            "clairic_merged": 0,
            "reading_time": {
                "feed": 0,
                "extracted": 0,
                "partial": 0,
                "unavailable": 0,
            },
            "title_gloss": {"enabled": enable_title_gloss, "glossed": 0},
            "insights": {"enabled": enable_insights, "status": "skipped"},
            "vitals": {"enabled": enable_vitals, "shown": False},
        }
        return flat_fallback_report, status

    enriched, rt_stats = reading_time.enrich_reading_times(working)

    gloss_status: dict[str, Any] = {"enabled": enable_title_gloss, "glossed": 0}
    if enable_title_gloss and enriched["stories"]:
        translator = (
            gloss_translate_fn
            if gloss_translate_fn is not None
            else _default_gloss_translator()
        )
        if translator is not None:
            enriched, gloss_stats = title_gloss.enrich_briefing_title_glosses(
                enriched, translator
            )
            gloss_status = {"enabled": True, **gloss_stats}
        else:
            gloss_status = {"enabled": True, "skipped": "missing_credentials"}

    pulse = daily_pulse.compute_pulse(enriched)

    insights_bullets: list[str] | None = None
    insights_status: dict[str, Any] = {"enabled": enable_insights, "status": "disabled"}
    if enable_insights:
        insights_bullets, raw_insights_status = daily_insights.generate_insights(
            enriched, request_fn=insights_request_fn
        )
        insights_status = {"enabled": True, **raw_insights_status}

    organized: dict[str, Any] | None = None
    if layout == "pillars":
        organized = briefing_layout.organize_pillars(enriched)
        body_md = briefing_layout.render_pillars_markdown(
            organized, read_time_formatter=reading_time.format_read_time
        )
    else:
        body_md = _render_flat_stories_markdown(enriched)

    vitals_md = ""
    vitals_status: dict[str, Any] = {"enabled": enable_vitals, "shown": False}
    if enable_vitals:
        vitals = weekly_vitals.compute_vitals(enriched, history_records=history_records)
        vitals_md = weekly_vitals.render_vitals_markdown(vitals)
        vitals_status = {
            "enabled": True,
            "shown": bool(vitals_md),
            "history_status": vitals["window"]["history_status"],
            "flaky_sources": len(vitals["source_health"]["flagged_sources"]),
        }

    generated = _parse_utc(enriched["generated_at"])
    lookback_hours = enriched["lookback_hours"]
    window_start = generated - dt.timedelta(hours=lookback_hours)

    stories = enriched["stories"]
    source_count = len({s["source"].casefold() for s in stories})
    publisher_count = pulse["unique_publishers"]

    sections: list[str] = ["# Daily AI News"]
    if enriched["selection"] == "rules-fallback":
        sections.append(
            "**Model selection unavailable: this entire report uses the existing "
            "rules fallback.**"
        )

    sections.append(
        f"{len(stories)} new {'story' if len(stories) == 1 else 'stories'} · "
        f"{source_count} {'source' if source_count == 1 else 'sources'} · "
        f"{publisher_count} {'publisher' if publisher_count == 1 else 'publishers'} · "
        f"Generated {generated.strftime('%Y-%m-%d %H:%M UTC')}"
    )
    sections.append(
        f"Coverage: last {lookback_hours} hours "
        f"({window_start.strftime('%Y-%m-%d %H:%M UTC')} through "
        f"{generated.strftime('%Y-%m-%d %H:%M UTC')}, inclusive)."
    )

    repeat_notes: list[str] = []
    if enriched.get("catch_up"):
        repeat_notes.append(
            "New articles appear first; repeated links are available in the catch-up "
            "section below."
        )
    legacy_count = enriched.get("legacy_release_count", 0)
    if legacy_count:
        repeat_notes.append(
            f"Repeat checks do not cover {legacy_count} older daily "
            f"{'report' if legacy_count == 1 else 'reports'}."
        )
    if repeat_notes:
        sections.append(" ".join(repeat_notes))

    sections.append(daily_pulse.render_pulse_markdown(pulse))

    if insights_bullets:
        insights_md = daily_insights.render_insights_markdown(
            insights_bullets, enriched
        )
        if insights_md:
            sections.append(insights_md)

    sections.append(body_md)

    catch_up_md = _render_catch_up_markdown(enriched)
    if catch_up_md:
        sections.append(catch_up_md)

    previous_reports_md = _render_previous_reports_markdown(enriched)
    if previous_reports_md:
        sections.append(previous_reports_md)

    if vitals_md:
        sections.append(vitals_md)

    sections.append(_render_diagnostics_and_policy(enriched, rt_stats, layout=layout))

    receipt_urls = _collect_receipt_urls(enriched, organized)
    sections.append(receipt_comment(enriched["report_date"], receipt_urls))

    rendered = "\n\n".join(part.strip() for part in sections if part and part.strip())
    rendered += "\n"

    status = {
        "layout": layout,
        "selection": enriched["selection"],
        "story_count": len(stories),
        "used_flat_fallback_report": False,
        "clairic_merged": clairic_merged,
        "pulse_mode": pulse["day_mode"],
        "reading_time": rt_stats,
        "title_gloss": gloss_status,
        "insights": insights_status,
        "vitals": vitals_status,
        "receipt_url_count": len(receipt_urls),
    }
    return rendered, status


def _parse_toggle(value: str, name: str) -> bool:
    normalized = value.strip().lower()
    if normalized not in VALID_TOGGLES:
        raise ValueError(f"Invalid {name}: {value!r}; expected 'on' or 'off'")
    return normalized == "on"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--briefing", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--status-output", type=Path, default=None)
    parser.add_argument("--publication-history", type=Path, default=None)
    parser.add_argument("--clairic-report", type=Path, default=None)
    parser.add_argument("--flat-fallback-report", type=Path, default=None)
    parser.add_argument(
        "--layout",
        choices=sorted(VALID_LAYOUTS),
        default=os.environ.get("REPORT_LAYOUT", "pillars").strip().lower() or "pillars",
    )
    parser.add_argument(
        "--insights",
        choices=sorted(VALID_TOGGLES),
        default=os.environ.get("REPORT_INSIGHTS", "on").strip().lower() or "on",
    )
    parser.add_argument(
        "--vitals",
        choices=sorted(VALID_TOGGLES),
        default=os.environ.get("REPORT_VITALS", "on").strip().lower() or "on",
    )
    parser.add_argument(
        "--title-gloss",
        choices=sorted(VALID_TOGGLES),
        default=os.environ.get("REPORT_TITLE_GLOSS", "on").strip().lower() or "on",
    )
    args = parser.parse_args(argv)

    briefing = briefing_schema.load_briefing(args.briefing)

    history_records = None
    if args.publication_history is not None and args.publication_history.exists():
        history_records = json.loads(
            args.publication_history.read_text(encoding="utf-8")
        )

    clairic_report_text = None
    if args.clairic_report is not None and args.clairic_report.exists():
        clairic_report_text = args.clairic_report.read_text(encoding="utf-8")

    flat_fallback_report = None
    if args.flat_fallback_report is not None and args.flat_fallback_report.exists():
        flat_fallback_report = args.flat_fallback_report.read_text(encoding="utf-8")

    rendered, status = render_briefing(
        briefing,
        layout=args.layout,
        enable_insights=_parse_toggle(args.insights, "--insights"),
        enable_vitals=_parse_toggle(args.vitals, "--vitals"),
        enable_title_gloss=_parse_toggle(args.title_gloss, "--title-gloss"),
        history_records=history_records,
        clairic_report_text=clairic_report_text,
        flat_fallback_report=flat_fallback_report,
    )

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(rendered, encoding="utf-8")
    if args.status_output is not None:
        args.status_output.parent.mkdir(parents=True, exist_ok=True)
        args.status_output.write_text(
            json.dumps(status, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    print(json.dumps({"render_briefing": status}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
