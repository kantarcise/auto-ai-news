"""Compute honest reading-time estimates from feed content and captured evidence."""

from __future__ import annotations

import copy
import math
from typing import Any

READING_WPM = 225
MIN_CONTENT_WORDS = 100
FEED_PROVENANCES = frozenset({"rss_content", "atom_content"})
BODY_PROVENANCES = frozenset({"partial_body", "extracted_body", "article_body"})


def _is_int(value: Any) -> bool:
    return type(value) is int


def compute_read_minutes(word_count: int) -> int:
    """Estimate reading time in whole minutes at 225 words per minute."""
    if not _is_int(word_count) or word_count < 1:
        raise ValueError("word_count must be a positive integer")
    return math.ceil(word_count / READING_WPM)


def _resolve_story_reading_time(
    story: dict[str, Any],
) -> tuple[int | None, int | None, str | None, str]:
    provenance = story.get("content_provenance")
    word_count = story.get("word_count")
    read_minutes = story.get("read_minutes")

    if (
        provenance in FEED_PROVENANCES
        and _is_int(word_count)
        and word_count >= MIN_CONTENT_WORDS
    ):
        minutes = (
            read_minutes
            if _is_int(read_minutes) and read_minutes >= 1
            else compute_read_minutes(word_count)
        )
        return word_count, minutes, provenance, "feed"

    evidence = story.get("evidence_stats")
    if isinstance(evidence, dict):
        ev_provenance = evidence.get("provenance")
        ev_words = evidence.get("word_count")
        if (
            ev_provenance == "article_body"
            and _is_int(ev_words)
            and ev_words >= MIN_CONTENT_WORDS
        ):
            is_partial = (
                evidence.get("completeness") == "partial"
                or evidence.get("truncated") is True
            )
            minutes = compute_read_minutes(ev_words)
            if is_partial:
                return ev_words, minutes, "partial_body", "partial"
            return ev_words, minutes, "extracted_body", "extracted"

    if (
        provenance in BODY_PROVENANCES
        and _is_int(word_count)
        and word_count >= MIN_CONTENT_WORDS
    ):
        minutes = (
            read_minutes
            if _is_int(read_minutes) and read_minutes >= 1
            else compute_read_minutes(word_count)
        )
        if provenance == "partial_body":
            return word_count, minutes, "partial_body", "partial"
        return word_count, minutes, "extracted_body", "extracted"

    return None, None, None, "unavailable"


def format_read_time(story: dict[str, Any]) -> str | None:
    """Format a story's reading-time label, or None when no qualifying text exists."""
    _, minutes, _, bucket = _resolve_story_reading_time(story)
    if minutes is None or bucket == "unavailable":
        return None
    if bucket == "feed":
        return f"~{minutes} min (feed content)"
    if bucket == "partial":
        return f"~{minutes}+ min (partial body)"
    return f"~{minutes} min (extracted body)"


def enrich_reading_times(
    briefing: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, int]]:
    """Return a deep-copied briefing with reading times enriched and summary counts."""
    updated = copy.deepcopy(briefing)
    stats = {
        "feed": 0,
        "extracted": 0,
        "partial": 0,
        "unavailable": 0,
    }
    for story in updated.get("stories", []):
        word_count, minutes, provenance, bucket = _resolve_story_reading_time(story)
        stats[bucket] += 1
        if bucket == "unavailable":
            story["read_minutes"] = None
        else:
            story["word_count"] = word_count
            story["read_minutes"] = minutes
            story["content_provenance"] = provenance
    return updated, stats
