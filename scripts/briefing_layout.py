"""Pillar-structured briefing organization, ecosystem rollup, and Markdown rendering.

Pure Python standard library (zero LLM calls). Consumes a validated
``briefing.json`` (schema_version 1) payload, classifies stories into four
editorial pillars, conservatively rolls up same-day platform availability pings
under matching Pillar 1 release stories while preserving all canonical URLs for
publication receipts, and renders scannable Markdown.
"""

from __future__ import annotations

import copy
import datetime as dt
import re
import unicodedata
from collections.abc import Callable
from typing import Any

try:
    from scripts.briefing_schema import validate_briefing
    from scripts.generate_report import (
        canonicalize_url,
        format_reading_time,
        markdown_escape,
        markdown_link,
        stars,
    )
except ModuleNotFoundError:
    from briefing_schema import validate_briefing
    from generate_report import (
        canonicalize_url,
        format_reading_time,
        markdown_escape,
        markdown_link,
        stars,
    )

PILLAR_DEFINITIONS: tuple[tuple[str, str], ...] = (
    ("launches_and_research", "Launches & Research"),
    ("deep_engineering", "Deep Engineering & Systems"),
    ("analysis_safety_policy", "Analysis, Safety & Policy"),
    ("ecosystem_updates", "Ecosystem & Product Updates"),
)

AVAILABILITY_PING_RE = re.compile(
    r"^(.+?)\s+now\s+available\s+on\s+(.+?)\s*$", re.IGNORECASE
)

_TOKEN_RE = re.compile(r"\d+(?:\.\d+)*|[^\W\d_]+")
_PARAM_SIZE_SUFFIX_RE = re.compile(
    r"(?:[\s\-_]+(?:[ae]?\d+(?:\.\d+)?[bm]|instruct|chat|base|preview|beta|"
    r"fp8|fp16|bf16|int4|int8|gguf|api))+$",
    re.IGNORECASE,
)
_EXPLICIT_SIZE_RE = re.compile(
    r"(?<![a-z0-9])([ae]?\d+(?:\.\d+)?[bm])(?![a-z0-9])",
    re.IGNORECASE,
)
_FLAVOR_TOKENS = frozenset({"instruct", "chat", "base"})
_QUANT_TOKENS = frozenset({"fp8", "fp16", "bf16", "int4", "int8", "gguf"})
_HEADLINE_SPLIT_RE = re.compile(r"\s*(?::|—|–|\s-\s)\s*")
_RULES_LAUNCH_TITLE_RE = re.compile(
    r"^(?:introducing|announcing|welcome|meet|releasing)\b"
    r"|\b(?:open model|vision-language model|weights|benchmark|technical report|arxiv)\b",
    re.IGNORECASE,
)
_RULES_SAFETY_POLICY_RE = re.compile(
    r"\b(?:alignment|safety|policy|governance|regulation|ethics|"
    r"red[- ]teaming|wellbeing|oversight|reward[- ]seeker)\b",
    re.IGNORECASE,
)
_RULES_CHANGELOG_URL_RE = re.compile(
    r"/(?:changelog|customer-stories)(?:/|$)",
    re.IGNORECASE,
)


def parse_availability_ping(title: str) -> tuple[str, str] | None:
    """Return ``(model_name, platform_name)`` for conservative availability pings."""
    match = AVAILABILITY_PING_RE.match((title or "").strip())
    if not match:
        return None
    model_name = match.group(1).strip()
    platform_name = match.group(2).strip().rstrip(".")
    if not model_name or not platform_name:
        return None
    return model_name, platform_name


def _normalize_model_tokens(text: str) -> tuple[str, ...]:
    normalized = unicodedata.normalize("NFKC", text or "").casefold()
    return tuple(_TOKEN_RE.findall(normalized))


def _model_match_candidates(model_name: str) -> list[tuple[str, ...]]:
    """Return candidate token sequences from most specific to base model family."""
    candidates: list[tuple[str, ...]] = []
    full_tokens = _normalize_model_tokens(model_name)
    if full_tokens:
        candidates.append(full_tokens)
    stripped = _PARAM_SIZE_SUFFIX_RE.sub("", model_name.strip()).strip(" -_")
    if stripped and stripped != model_name.strip():
        base_tokens = _normalize_model_tokens(stripped)
        if base_tokens and base_tokens not in candidates:
            candidates.append(base_tokens)
    # Conservative threshold: require at least 2 tokens (e.g. "qwen", "4") or a
    # single distinctive identifier of length >= 5 so generic words never match.
    return [
        tokens
        for tokens in candidates
        if len(tokens) >= 2 or (len(tokens) == 1 and len(tokens[0]) >= 5)
    ]


def _contains_contiguous_subsequence(
    haystack: tuple[str, ...], needle: tuple[str, ...]
) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    limit = len(haystack) - len(needle) + 1
    return any(haystack[idx : idx + len(needle)] == needle for idx in range(limit))


def classify_story_pillar(story: dict[str, Any]) -> str:
    """Classify a single briefing story into one of the four pillar keys."""
    title = story.get("title") or ""
    answers = story.get("answers")
    if isinstance(answers, dict):
        article_type = answers.get("article_type")
        engineering_detail = answers.get("engineering_detail")
        if article_type == "research or model release":
            return "launches_and_research"
        if article_type == "technical explanation":
            return "deep_engineering"
        if article_type in {"opinion or discussion", "substantive case study"}:
            return "analysis_safety_policy"
        if parse_availability_ping(title) is not None:
            return "ecosystem_updates"
        if engineering_detail == "yes":
            return "deep_engineering"
        return "ecosystem_updates"

    # Rules / rules-fallback classification when model answers are absent.
    category = story.get("category") or "other"
    url = story.get("url") or ""
    if parse_availability_ping(title) is not None or _RULES_CHANGELOG_URL_RE.search(
        url
    ):
        return "ecosystem_updates"
    if category == "commentary" or _RULES_SAFETY_POLICY_RE.search(title):
        return "analysis_safety_policy"
    if category in {"frontier_lab", "research"} or _RULES_LAUNCH_TITLE_RE.search(title):
        return "launches_and_research"
    if category == "engineering":
        return "deep_engineering"
    return "ecosystem_updates"


def _story_sort_key(story: dict[str, Any]) -> tuple[float, int]:
    return (-float(story["rank_score"]), int(story["rank"]))


def _extract_explicit_variants(text: str) -> tuple[set[str], set[str], set[str]]:
    """Extract explicit parameter-size, checkpoint-flavor, and quant tokens."""
    normalized = unicodedata.normalize("NFKC", text or "").casefold()
    sizes = set(_EXPLICIT_SIZE_RE.findall(normalized))
    words = set(re.findall(r"[a-z0-9]+", normalized))
    flavors = words & _FLAVOR_TOKENS
    quants = words & _QUANT_TOKENS
    return sizes, flavors, quants


def _variants_compatible(model_name: str, release_title: str) -> bool:
    """Reject releases whose explicit size/flavor/quant variants conflict."""
    ping_sizes, ping_flavors, ping_quants = _extract_explicit_variants(model_name)
    headline_prefix = _HEADLINE_SPLIT_RE.split(
        (release_title or "").strip(), maxsplit=1
    )[0]
    rel_sizes, rel_flavors, rel_quants = _extract_explicit_variants(headline_prefix)
    if (
        ping_sizes
        and rel_sizes
        and not (ping_sizes <= rel_sizes or rel_sizes <= ping_sizes)
    ):
        return False
    if ping_flavors and rel_flavors and ping_flavors.isdisjoint(rel_flavors):
        return False
    return not (ping_quants and rel_quants and ping_quants.isdisjoint(rel_quants))


def _match_pillar1_story(
    model_name: str,
    pillar1_stories: list[dict[str, Any]],
    pillar1_tokens: dict[str, tuple[str, ...]],
) -> dict[str, Any] | None:
    """Find the best matching Pillar 1 story for a rolled-up model name."""
    candidates = _model_match_candidates(model_name)
    if not candidates:
        return None
    compatible = [
        story
        for story in pillar1_stories
        if _variants_compatible(model_name, story["title"])
    ]
    if not compatible:
        return None
    for needle in candidates:
        matches = [
            story
            for story in compatible
            if _contains_contiguous_subsequence(
                pillar1_tokens[story["canonical_url"]], needle
            )
        ]
        if matches:
            return min(matches, key=_story_sort_key)
    return None


def organize_pillars(briefing: dict[str, Any]) -> dict[str, Any]:
    """Organize a validated briefing.json payload into four pillars with rollup.

    Returns a new JSON-serializable dictionary without mutating ``briefing``.
    All canonical URLs — including rolled-up availability pings and alternate
    coverage links — are preserved in ``receipt_urls`` and on each story's
    ``availability_updates`` list.
    """
    validated = validate_briefing(briefing)
    buckets: dict[str, list[dict[str, Any]]] = {
        key: [] for key, _ in PILLAR_DEFINITIONS
    }

    for raw_story in validated["stories"]:
        story = copy.deepcopy(raw_story)
        pillar_key = classify_story_pillar(story)
        story["pillar"] = pillar_key
        story["availability_updates"] = []
        buckets[pillar_key].append(story)

    for stories in buckets.values():
        stories.sort(key=_story_sort_key)

    pillar1 = buckets["launches_and_research"]
    pillar1_tokens = {
        story["canonical_url"]: _normalize_model_tokens(story["title"])
        for story in pillar1
    }

    rolled_up_count = 0
    for pillar_key in (
        "ecosystem_updates",
        "deep_engineering",
        "analysis_safety_policy",
    ):
        remaining: list[dict[str, Any]] = []
        for story in buckets[pillar_key]:
            ping = parse_availability_ping(story["title"])
            target = (
                _match_pillar1_story(ping[0], pillar1, pillar1_tokens)
                if ping is not None
                else None
            )
            if ping is not None and target is not None:
                model_name, platform_name = ping
                target["availability_updates"].append(
                    {
                        "model": model_name,
                        "platform": platform_name,
                        "source": story["source"],
                        "title": story["title"],
                        "url": story["url"],
                        "canonical_url": story["canonical_url"],
                        "published": story["published"],
                        "rank": story["rank"],
                        "rank_score": story["rank_score"],
                    }
                )
                rolled_up_count += 1
            else:
                remaining.append(story)
        buckets[pillar_key] = remaining

    for story in pillar1:
        story["availability_updates"].sort(key=_story_sort_key)

    receipt_url_set: set[str] = {
        canonicalize_url(url) for url in validated["receipt_urls"]
    }
    for raw_story in validated["stories"]:
        receipt_url_set.add(raw_story["canonical_url"])
        for alt in raw_story["alternate_coverage"]:
            receipt_url_set.add(canonicalize_url(alt["url"]))

    pillars = [
        {
            "key": key,
            "title": title,
            "stories": buckets[key],
        }
        for key, title in PILLAR_DEFINITIONS
    ]

    story_count = sum(len(pillar["stories"]) for pillar in pillars)
    return {
        "schema_version": validated["schema_version"],
        "report_date": validated["report_date"],
        "generated_at": validated["generated_at"],
        "lookback_hours": validated["lookback_hours"],
        "selection": validated["selection"],
        "model": validated["model"],
        "policy": validated["policy"],
        "history_enabled": validated["history_enabled"],
        "pillars": pillars,
        "rolled_up_count": rolled_up_count,
        "story_count": story_count,
        "total_input_stories": len(validated["stories"]),
        "receipt_urls": sorted(receipt_url_set),
    }


def _format_published_date(published: str | None) -> str:
    if not published:
        return "Date unknown"
    iso = published[:-1] + "+00:00" if published.endswith("Z") else published
    parsed = dt.datetime.fromisoformat(iso)
    return parsed.astimezone(dt.timezone.utc).strftime("%Y-%m-%d")


def _format_reading_time(story: dict[str, Any]) -> str | None:
    read_minutes = story.get("read_minutes")
    if read_minutes is None:
        return None
    provenance = story.get("content_provenance") or "missing"
    if provenance == "partial_body":
        return f"~{read_minutes}+ min (partial body)"
    if provenance in {"article_body", "extracted_body"}:
        return f"~{format_reading_time(read_minutes)} (extracted body)"
    if provenance in {"rss_content", "atom_content"}:
        return f"~{format_reading_time(read_minutes)} (feed content)"
    return f"~{format_reading_time(read_minutes)}"


def _format_availability_link(update: dict[str, Any]) -> str:
    platform = update["platform"]
    source = update["source"]
    link = markdown_link(platform, update["url"])
    if source.casefold() in platform.casefold():
        return link
    return f"{link} ({markdown_escape(source)})"


def _render_story_lines(
    index: int,
    story: dict[str, Any],
    *,
    read_time_formatter: Callable[[dict[str, Any]], str | None] | None = None,
) -> list[str]:
    indent = " " * (len(str(index)) + 2)
    title_link = markdown_link(story["title"], story["url"])
    title_line = f"{index}. **{title_link}**"
    title_gloss = story.get("title_gloss")
    if title_gloss:
        title_line += f" ({markdown_escape(title_gloss)})"

    meta_parts = [
        stars(story["stars"]),
        markdown_escape(story["source"]),
        _format_published_date(story.get("published")),
    ]
    read_time = (
        read_time_formatter(story)
        if read_time_formatter is not None
        else _format_reading_time(story)
    )
    if read_time:
        meta_parts.append(read_time)
    meta_line = f"{indent}" + " · ".join(meta_parts)

    story_lines = [title_line, meta_line]

    clairic = story.get("clairic_detail")
    if isinstance(clairic, dict) and clairic.get("text"):
        attribution = (
            "Source detail (Clairic, English rendering)"
            if clairic.get("english_rendering")
            else "Source detail (Clairic)"
        )
        story_lines.append(f"{indent}{attribution}: {markdown_escape(clairic['text'])}")

    alternates = story.get("alternate_coverage") or []
    if alternates:
        alt_links = "; ".join(
            markdown_link(alt["source"], alt["url"]) for alt in alternates
        )
        story_lines.append(f"{indent}Also published by: {alt_links}")

    availability_updates = story.get("availability_updates") or []
    if availability_updates:
        avail_links = "; ".join(
            _format_availability_link(update) for update in availability_updates
        )
        story_lines.append(f"{indent}Also available on: {avail_links}")

    for idx in range(len(story_lines) - 1):
        story_lines[idx] += "  "
    story_lines.append("")
    return story_lines


def render_pillars_markdown(
    organized: dict[str, Any],
    *,
    read_time_formatter: Callable[[dict[str, Any]], str | None] | None = None,
) -> str:
    """Render an ``organize_pillars`` result into pillar-structured Markdown."""
    lines: list[str] = []
    if organized.get("selection") == "rules-fallback":
        lines.extend(
            [
                "**Model selection unavailable: pillar grouping uses the rules fallback.**",
                "",
            ]
        )

    pillars = organized.get("pillars") or []
    non_empty = [pillar for pillar in pillars if pillar.get("stories")]
    if not non_empty:
        lines.append(
            "No accessible AI-related articles found within the coverage window."
        )
        return "\n".join(lines) + "\n"

    for pillar in non_empty:
        lines.extend([f"## {pillar['title']}", ""])
        for index, story in enumerate(pillar["stories"], start=1):
            lines.extend(
                _render_story_lines(
                    index, story, read_time_formatter=read_time_formatter
                )
            )

    return "\n".join(lines).rstrip("\n") + "\n"
