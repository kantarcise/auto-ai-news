"""Compute and render 7-Day AI Vitals and weekly shift lens (pure stdlib, 0 LLM calls)."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from scripts.generate_report import markdown_escape, normalize_space

FRONTIER_RESEARCH_CATEGORIES = frozenset({"frontier_lab", "research"})
NON_SKIPPED_DIAGNOSTIC_PREFIXES = ("Selection: ", "Freshness: ", "Content: ")
DEFAULT_WINDOW_DAYS = 7
DEFAULT_FLAKY_THRESHOLD = 3
STEADY_DELTA_THRESHOLD = 0.25
STEADY_PCT_THRESHOLD = 5.0
SOURCES_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "sources.json"


def _parse_utc_date(value: Any, name: str) -> dt.date:
    """Parse a YYYY-MM-DD date or timezone-aware ISO-8601 timestamp into a UTC date."""
    if isinstance(value, dt.datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"{name} must be timezone-aware")
        return value.astimezone(dt.timezone.utc).date()
    if isinstance(value, dt.date):
        return value
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty date or timestamp string")
    text = value.strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            parsed_date = dt.date.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"{name} must be a valid YYYY-MM-DD date") from exc
        if parsed_date.isoformat() != text:
            raise ValueError(f"{name} must be YYYY-MM-DD")
        return parsed_date
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed_dt = dt.datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(
            f"{name} must be a valid YYYY-MM-DD date or ISO-8601 timestamp"
        ) from exc
    if parsed_dt.tzinfo is None or parsed_dt.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return parsed_dt.astimezone(dt.timezone.utc).date()


def _default_disabled_sources() -> frozenset[str]:
    """Load disabled source names from config/sources.json when available."""
    try:
        raw = json.loads(SOURCES_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return frozenset()
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(
        str(entry["name"]).strip()
        for entry in raw
        if isinstance(entry, dict)
        and entry.get("enabled") is False
        and isinstance(entry.get("name"), str)
        and entry["name"].strip()
    )


def history_records_from_publication_history(
    history: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Convert a scripts/publication_history.py payload into normalized history records.

    Publication receipts record canonical URLs (including alternate coverage), not
    story counts, so receipt-only records leave ``story_count`` as ``None`` (unknown).
    """
    published = history.get("published")
    if not isinstance(published, Mapping):
        raise TypeError("publication_history.published must be a mapping")
    records: list[dict[str, Any]] = []
    for date_str, urls in sorted(published.items()):
        _parse_utc_date(date_str, "published date")
        url_list = list(urls) if isinstance(urls, list) else []
        records.append(
            {
                "report_date": date_str,
                "urls": url_list,
                "story_count": None,
            }
        )
    return records


_LAB_LIST_KEYS = ("active_frontier_labs", "active_labs", "frontier_publishers")


def _extract_lab_entries(
    record: Mapping[str, Any],
) -> tuple[bool, list[tuple[str, str, int]]]:
    """Return (has_lab_info, [(publisher, category, count)]) for frontier/research stories."""
    entries: list[tuple[str, str, int]] = []
    stories = record.get("stories")
    if isinstance(stories, list):
        for story in stories:
            if not isinstance(story, Mapping):
                continue
            category = story.get("category")
            if category not in FRONTIER_RESEARCH_CATEGORIES:
                continue
            publisher = story.get("publisher") or story.get("source") or ""
            if isinstance(publisher, str) and publisher.strip():
                entries.append((normalize_space(publisher), str(category), 1))
        return True, entries

    has_lab_info = False
    for key in _LAB_LIST_KEYS:
        raw_labs = record.get(key)
        if not isinstance(raw_labs, list):
            continue
        has_lab_info = True
        for item in raw_labs:
            if isinstance(item, str) and item.strip():
                entries.append((normalize_space(item), "frontier_lab", 1))
            elif isinstance(item, Mapping):
                name = item.get("publisher") or item.get("source") or item.get("name")
                if not isinstance(name, str) or not name.strip():
                    continue
                category = item.get("category", "frontier_lab")
                if category not in FRONTIER_RESEARCH_CATEGORIES:
                    continue
                raw_count = item.get("count", item.get("story_count", 1))
                count = raw_count if type(raw_count) is int and raw_count > 0 else 1
                entries.append((normalize_space(name), str(category), count))
    return has_lab_info, entries


def _extract_skipped_diagnostics(
    record: Mapping[str, Any],
) -> tuple[bool, dict[str, str]]:
    """Return (has_diagnostics_field, {source: message}) for skipped-source diagnostics."""
    has_diag_info = False
    skipped: dict[str, str] = {}

    if "diagnostics" in record and record["diagnostics"] is not None:
        raw_diags = record["diagnostics"]
        if isinstance(raw_diags, list):
            has_diag_info = True
            for entry in raw_diags:
                source: Any = None
                message: Any = None
                if isinstance(entry, Mapping):
                    source = entry.get("source")
                    message = entry.get("message")
                elif isinstance(entry, (tuple, list)) and len(entry) == 2:
                    source, message = entry
                if not isinstance(source, str) or not source.strip():
                    continue
                msg_text = (
                    normalize_space(message)
                    if isinstance(message, str) and message.strip()
                    else "Unavailable."
                )
                if msg_text.startswith(NON_SKIPPED_DIAGNOSTIC_PREFIXES):
                    continue
                skipped.setdefault(normalize_space(source), msg_text)

    if "skipped_sources" in record and record["skipped_sources"] is not None:
        raw_skipped = record["skipped_sources"]
        if isinstance(raw_skipped, list):
            has_diag_info = True
            for item in raw_skipped:
                if isinstance(item, str) and item.strip():
                    skipped.setdefault(normalize_space(item), "Skipped.")
                elif isinstance(item, Mapping):
                    source = item.get("source") or item.get("name")
                    message = item.get("message") or "Skipped."
                    if isinstance(source, str) and source.strip():
                        msg_text = (
                            normalize_space(message)
                            if isinstance(message, str) and message.strip()
                            else "Skipped."
                        )
                        skipped.setdefault(normalize_space(source), msg_text)

    return has_diag_info, skipped


def _extract_story_count(record: Mapping[str, Any]) -> int | None:
    """Extract a recorded story count, or None when only receipt URLs are available."""
    for key in ("story_count", "new_stories"):
        if key in record and record[key] is not None:
            count = record[key]
            if type(count) is not int or count < 0:
                raise ValueError(f"history record {key} must be a non-negative integer")
            return count
    stories = record.get("stories")
    if isinstance(stories, list):
        return len(stories)
    return None


def _normalize_history_records(
    history_records: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None,
    today: dt.date,
) -> dict[dt.date, dict[str, Any]]:
    """Normalize, deduplicate, and filter historical records strictly before today (UTC)."""
    if history_records is None:
        return {}
    if isinstance(history_records, Mapping):
        if "published" in history_records:
            items: Sequence[Mapping[str, Any]] = (
                history_records_from_publication_history(history_records)
            )
        else:
            raise TypeError(
                "history_records must be a sequence of records or a publication_history mapping"
            )
    else:
        items = history_records

    by_date: dict[dt.date, dict[str, Any]] = {}
    for index, record in enumerate(items):
        if not isinstance(record, Mapping):
            raise TypeError(f"history_records[{index}] must be a mapping")
        raw_date = (
            record.get("report_date")
            or record.get("date")
            or record.get("generated_at")
        )
        record_date = _parse_utc_date(raw_date, f"history_records[{index}].report_date")
        if record_date >= today:
            continue
        story_count = _extract_story_count(record)
        has_labs, labs = _extract_lab_entries(record)
        has_diag, skipped = _extract_skipped_diagnostics(record)

        existing = by_date.get(record_date)
        if existing is None:
            by_date[record_date] = {
                "report_date": record_date,
                "story_count": story_count,
                "labs": list(labs),
                "has_labs": has_labs,
                "has_diagnostics": has_diag,
                "skipped_sources": dict(skipped),
            }
        else:
            if story_count is not None:
                if existing["story_count"] is None:
                    existing["story_count"] = story_count
                else:
                    existing["story_count"] = max(existing["story_count"], story_count)
            if has_labs:
                existing["has_labs"] = True
            if labs:
                existing["labs"].extend(labs)
            if has_diag:
                existing["has_diagnostics"] = True
                for src, msg in skipped.items():
                    existing["skipped_sources"].setdefault(src, msg)
    return by_date


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    word = singular if count == 1 else (plural or f"{singular}s")
    return f"{count} {word}"


def _format_signed(value: float, suffix: str = "") -> str:
    sign = "+" if value > 0 else ""
    return f"{sign}{value:.1f}{suffix}"


def _build_pulse_addendum(vitals: Mapping[str, Any]) -> str:
    """Build a compact 1-line pulse addendum summarizing 7-day vitals."""
    window = vitals["window"]
    volume = vitals["volume"]
    labs = vitals["active_frontier_labs"]
    momentum = vitals["recurring_momentum"]
    flagged = vitals["source_health"]["flagged_sources"]

    parts: list[str] = []
    history_status = window["history_status"]
    if history_status == "empty":
        parts.append(
            f"Vitals (today): {_plural(volume['today_stories'], 'story', 'stories')}"
        )
    elif volume["prior_7d_avg"] is not None:
        if volume["delta_pct"] is not None:
            delta_text = f"{_format_signed(volume['delta_pct'], '%')} vs. prior 7d"
        else:
            delta_text = (
                f"{_format_signed(volume['delta_per_day'], '/day')} vs. prior 7d"
            )
        parts.append(
            f"7-day vitals: {volume['current_7d_avg']:.1f} stories/day ({delta_text})"
        )
    else:
        days = window["current_days_with_data"]
        parts.append(
            f"7-day vitals: {volume['current_7d_avg']:.1f} stories/day ({days}d recorded)"
        )

    if labs:
        parts.append(f"{_plural(len(labs), 'frontier/research lab')} active")
    if momentum["catch_up_count"] > 0:
        parts.append(
            f"{_plural(momentum['catch_up_count'], 'recurring catch-up story', 'recurring catch-up stories')}"
        )
    if flagged:
        parts.append(f"{_plural(len(flagged), 'feed')} flagged")

    return " · ".join(parts)


def compute_vitals(
    briefing: Mapping[str, Any],
    history_records: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    *,
    enabled_sources: Iterable[str] | None = None,
    disabled_sources: Iterable[str] | None = None,
    flaky_threshold: int = DEFAULT_FLAKY_THRESHOLD,
) -> dict[str, Any]:
    """Compute 7-Day AI Vitals from today's briefing and optional historical records.

    Args:
        briefing: Validated briefing.json mapping for today's UTC report date.
        history_records: Optional sequence of prior daily summaries/briefings/receipts,
            or a publication_history mapping. Empty/None is handled cleanly for local runs.
        enabled_sources: Optional allowlist of enabled source names for flakiness checks.
        disabled_sources: Optional set of disabled source names excluded from flakiness checks.
            When both enabled_sources and disabled_sources are None, disabled sources from
            config/sources.json are excluded automatically.
        flaky_threshold: Minimum distinct skipped days in the 7-day window to flag a source.

    Returns:
        JSON-serializable dict with window, volume, active_frontier_labs,
        recurring_momentum, source_health, and pulse_addendum.
    """
    if not isinstance(briefing, Mapping):
        raise TypeError("briefing must be a mapping")
    if type(flaky_threshold) is not int or flaky_threshold < 1:
        raise ValueError("flaky_threshold must be an integer >= 1")

    raw_report_date = briefing.get("report_date") or briefing.get("generated_at")
    today = _parse_utc_date(raw_report_date, "briefing.report_date")

    current_start = today - dt.timedelta(days=DEFAULT_WINDOW_DAYS - 1)
    prior_end = current_start - dt.timedelta(days=1)
    prior_start = prior_end - dt.timedelta(days=DEFAULT_WINDOW_DAYS - 1)

    history_by_date = _normalize_history_records(history_records, today)

    today_stories = briefing.get("stories")
    if not isinstance(today_stories, list):
        raise TypeError("briefing.stories must be a list")
    today_count = len(today_stories)
    _, today_labs = _extract_lab_entries(briefing)
    today_has_diag, today_skipped = _extract_skipped_diagnostics(briefing)

    today_record = {
        "report_date": today,
        "story_count": today_count,
        "labs": today_labs,
        "has_labs": True,
        "has_diagnostics": today_has_diag,
        "skipped_sources": today_skipped,
    }

    current_window_records = [
        rec
        for day, rec in sorted(history_by_date.items())
        if current_start <= day < today
    ]
    current_window_records.append(today_record)

    prior_window_records = [
        rec
        for day, rec in sorted(history_by_date.items())
        if prior_start <= day <= prior_end
    ]

    current_volume_records = [
        rec for rec in current_window_records if rec["story_count"] is not None
    ]
    prior_volume_records = [
        rec for rec in prior_window_records if rec["story_count"] is not None
    ]

    current_days = len(current_volume_records)
    prior_days = len(prior_volume_records)
    current_unknown_days = len(current_window_records) - current_days
    prior_unknown_days = len(prior_window_records) - prior_days
    has_any_history = bool(history_by_date)

    if not has_any_history:
        history_status = "empty"
    elif current_days == DEFAULT_WINDOW_DAYS and prior_days == DEFAULT_WINDOW_DAYS:
        history_status = "full"
    elif current_days == DEFAULT_WINDOW_DAYS and prior_days > 0:
        history_status = "partial"
    else:
        history_status = "sparse"

    current_total = sum(rec["story_count"] for rec in current_volume_records)
    current_avg = round(current_total / current_days, 2)

    if prior_days > 0:
        prior_total: int | None = sum(
            rec["story_count"] for rec in prior_volume_records
        )
        prior_avg: float | None = round(prior_total / prior_days, 2)
        delta_per_day: float | None = round(current_avg - prior_avg, 2)
        if prior_avg > 0:
            delta_pct: float | None = round(
                ((current_avg - prior_avg) / prior_avg) * 100.0, 1
            )
        else:
            delta_pct = None

        if prior_avg == 0 and current_avg == 0:
            direction = "steady"
        elif prior_avg == 0 and current_avg > 0:
            direction = "up"
        elif abs(delta_per_day) < STEADY_DELTA_THRESHOLD or (
            delta_pct is not None and abs(delta_pct) < STEADY_PCT_THRESHOLD
        ):
            direction = "steady"
        else:
            direction = "up" if delta_per_day > 0 else "down"
    else:
        prior_total = None
        prior_avg = None
        delta_per_day = None
        delta_pct = None
        direction = "insufficient_history"

    # Active frontier_lab / research publishers across the current 7-day window.
    lab_agg: dict[str, dict[str, Any]] = {}
    for rec in current_window_records:
        day_iso = rec["report_date"].isoformat()
        for publisher, category, count in rec["labs"]:
            entry = lab_agg.get(publisher)
            if entry is None:
                lab_agg[publisher] = {
                    "publisher": publisher,
                    "category": category,
                    "story_count": count,
                    "days": {day_iso},
                    "last_seen": day_iso,
                }
            else:
                entry["story_count"] += count
                entry["days"].add(day_iso)
                entry["last_seen"] = max(entry["last_seen"], day_iso)
                if category == "frontier_lab":
                    entry["category"] = "frontier_lab"

    active_frontier_labs = [
        {
            "publisher": item["publisher"],
            "category": item["category"],
            "story_count": item["story_count"],
            "days_active": len(item["days"]),
            "last_seen": item["last_seen"],
        }
        for item in sorted(
            lab_agg.values(),
            key=lambda row: (
                -row["story_count"],
                -len(row["days"]),
                row["publisher"].casefold(),
                row["publisher"],
            ),
        )
    ]

    # Multi-day recurring momentum from today's catch_up stories.
    raw_catch_up = briefing.get("catch_up")
    catch_up_items = raw_catch_up if isinstance(raw_catch_up, list) else []
    catch_up_sources: set[str] = set()
    max_span_days = 0
    oldest_prev_date: dt.date | None = None
    for item in catch_up_items:
        if not isinstance(item, Mapping):
            continue
        source = item.get("source")
        if isinstance(source, str) and source.strip():
            catch_up_sources.add(normalize_space(source))
        prev_raw = item.get("previous_report_date")
        if prev_raw is not None:
            prev_date = _parse_utc_date(prev_raw, "catch_up.previous_report_date")
            span = max(1, (today - prev_date).days + 1)
            max_span_days = max(max_span_days, span)
            if oldest_prev_date is None or prev_date < oldest_prev_date:
                oldest_prev_date = prev_date

    # Source health flags across the current 7-day window.
    enabled_set = (
        {
            normalize_space(s)
            for s in enabled_sources
            if isinstance(s, str) and s.strip()
        }
        if enabled_sources is not None
        else None
    )
    if disabled_sources is not None:
        disabled_set = {
            normalize_space(s)
            for s in disabled_sources
            if isinstance(s, str) and s.strip()
        }
    elif enabled_set is None:
        disabled_set = set(_default_disabled_sources())
    else:
        disabled_set = set()

    historical_lab_days = sum(
        1 for rec in current_window_records[:-1] if rec.get("has_labs")
    )
    historical_diag_days = sum(
        1 for rec in current_window_records[:-1] if rec["has_diagnostics"]
    )
    diagnostics_days_observed = sum(
        1 for rec in current_window_records if rec["has_diagnostics"]
    )

    skipped_by_source: dict[str, dict[str, Any]] = {}
    if historical_diag_days > 0 or flaky_threshold == 1:
        for rec in current_window_records:
            day_iso = rec["report_date"].isoformat()
            for source, message in rec["skipped_sources"].items():
                if source in disabled_set:
                    continue
                if enabled_set is not None and source not in enabled_set:
                    continue
                bucket = skipped_by_source.get(source)
                if bucket is None:
                    skipped_by_source[source] = {
                        "source": source,
                        "dates": [day_iso],
                        "latest_message": message,
                    }
                else:
                    bucket["dates"].append(day_iso)
                    bucket["latest_message"] = message

    flagged_sources = [
        {
            "source": bucket["source"],
            "skipped_days": len(bucket["dates"]),
            "dates": sorted(bucket["dates"]),
            "latest_message": bucket["latest_message"],
        }
        for bucket in sorted(
            skipped_by_source.values(),
            key=lambda row: (
                -len(row["dates"]),
                row["source"].casefold(),
                row["source"],
            ),
        )
        if len(bucket["dates"]) >= flaky_threshold
    ]

    vitals: dict[str, Any] = {
        "report_date": today.isoformat(),
        "window": {
            "current_start": current_start.isoformat(),
            "current_end": today.isoformat(),
            "prior_start": prior_start.isoformat(),
            "prior_end": prior_end.isoformat(),
            "current_days_with_data": current_days,
            "prior_days_with_data": prior_days,
            "current_unknown_story_count_days": current_unknown_days,
            "prior_unknown_story_count_days": prior_unknown_days,
            "historical_lab_days": historical_lab_days,
            "history_status": history_status,
        },
        "volume": {
            "today_stories": today_count,
            "current_7d_total": current_total,
            "current_7d_avg": current_avg,
            "prior_7d_total": prior_total,
            "prior_7d_avg": prior_avg,
            "delta_per_day": delta_per_day,
            "delta_pct": delta_pct,
            "direction": direction,
            "unknown_story_count_days": current_unknown_days + prior_unknown_days,
        },
        "active_frontier_labs": active_frontier_labs,
        "recurring_momentum": {
            "catch_up_count": len(catch_up_items),
            "unique_sources": sorted(catch_up_sources),
            "max_span_days": max_span_days,
            "oldest_previous_report_date": (
                oldest_prev_date.isoformat() if oldest_prev_date is not None else None
            ),
        },
        "source_health": {
            "diagnostics_days_observed": diagnostics_days_observed,
            "historical_diagnostics_days": historical_diag_days,
            "threshold": flaky_threshold,
            "flagged_sources": flagged_sources,
        },
    }
    vitals["pulse_addendum"] = _build_pulse_addendum(vitals)
    return vitals


def render_pulse_addendum(vitals: Mapping[str, Any]) -> str:
    """Return the compact 1-line pulse addendum string for optional header inclusion."""
    addendum = vitals.get("pulse_addendum")
    if isinstance(addendum, str) and addendum.strip():
        return addendum.strip()
    return _build_pulse_addendum(vitals)


def render_vitals_markdown(
    vitals: Mapping[str, Any],
    *,
    include_pulse_addendum: bool = False,
) -> str:
    """Render 7-Day AI Vitals as a compact expandable <details> block (+ optional pulse line)."""
    window = vitals["window"]
    volume = vitals["volume"]
    labs = vitals["active_frontier_labs"]
    momentum = vitals["recurring_momentum"]
    health = vitals["source_health"]
    history_status = window["history_status"]

    if history_status == "empty":
        summary = f"7-Day AI Vitals ({vitals['report_date']} UTC · today only)"
    elif history_status in {"sparse", "partial"}:
        summary = (
            f"7-Day AI Vitals ({window['current_start']} to {window['current_end']} UTC"
            " · partial history)"
        )
    else:
        summary = f"7-Day AI Vitals ({window['current_start']} to {window['current_end']} UTC)"

    lines: list[str] = []
    if include_pulse_addendum:
        lines.extend([render_pulse_addendum(vitals), ""])

    lines.extend(["<details>", f"<summary>{summary}</summary>", ""])

    # 1. Volume vs. baseline
    unknown_days = volume.get("unknown_story_count_days", 0)
    unknown_note = (
        f"; {_plural(unknown_days, 'day')} with unknown story count excluded"
        if unknown_days > 0
        else ""
    )
    if history_status == "empty":
        lines.append(
            f"- **Volume**: {_plural(volume['today_stories'], 'new story', 'new stories')} today "
            "(no prior history supplied for 7-day baseline)."
        )
    elif volume["prior_7d_avg"] is not None:
        delta_bits = [f"{_format_signed(volume['delta_per_day'], '/day')}"]
        if volume["delta_pct"] is not None:
            delta_bits.append(_format_signed(volume["delta_pct"], "%"))
        delta_summary = ", ".join(delta_bits)
        lines.append(
            f"- **Volume vs. prior 7 days**: {volume['current_7d_avg']:.1f} new stories/day "
            f"across {_plural(window['current_days_with_data'], 'day')} "
            f"(vs. {volume['prior_7d_avg']:.1f}/day across "
            f"{_plural(window['prior_days_with_data'], 'prior day')}; "
            f"{delta_summary}; today: {volume['today_stories']}{unknown_note})."
        )
    else:
        lines.append(
            f"- **Volume**: {volume['current_7d_avg']:.1f} new stories/day "
            f"across {_plural(window['current_days_with_data'], 'recorded day')} "
            f"in the last 7 days (today: {volume['today_stories']}; "
            f"prior 7-day baseline unavailable{unknown_note})."
        )

    # 2. Active frontier labs & research publishers
    lab_scope = "7d" if window.get("historical_lab_days", 0) > 0 else "today"
    if labs:
        formatted_labs = ", ".join(
            f"{markdown_escape(item['publisher'])} ({item['story_count']})"
            for item in labs
        )
        lines.append(
            f"- **Active frontier & research labs ({lab_scope})**: {formatted_labs}."
        )
    else:
        lines.append(
            f"- **Active frontier & research labs ({lab_scope})**: None recorded."
        )

    # 3. Multi-day recurring momentum
    catch_up_count = momentum["catch_up_count"]
    if catch_up_count > 0:
        detail_parts: list[str] = []
        if momentum["max_span_days"] > 0:
            detail_parts.append(f"up to {momentum['max_span_days']}-day span")
        if momentum["unique_sources"]:
            escaped_sources = ", ".join(
                markdown_escape(src) for src in momentum["unique_sources"]
            )
            detail_parts.append(f"sources: {escaped_sources}")
        suffix = f" ({'; '.join(detail_parts)})" if detail_parts else ""
        lines.append(
            "- **Multi-day recurring momentum**: "
            f"{_plural(catch_up_count, 'catch-up story', 'catch-up stories')} "
            f"still active across multiple reports{suffix}."
        )
    else:
        lines.append(
            "- **Multi-day recurring momentum**: None (no catch-up stories active)."
        )

    # 4. Source health flags
    flagged = health["flagged_sources"]
    threshold = health["threshold"]
    historical_diag_days = health["historical_diagnostics_days"]
    if flagged:
        flag_items = "; ".join(
            f"**{markdown_escape(item['source'])}** "
            f"({item['skipped_days']}/{DEFAULT_WINDOW_DAYS} days; "
            f"latest: {markdown_escape(item['latest_message'])})"
            for item in flagged
        )
        lines.append(
            f"- **Source health (7d)**: {_plural(len(flagged), 'enabled source')} "
            f"flagged (skipped >= {threshold} days): {flag_items}."
        )
    elif historical_diag_days == 0:
        lines.append(
            "- **Source health**: Historical diagnostics not supplied; "
            "7-day flakiness check requires multiple days of diagnostics."
        )
    else:
        lines.append(
            f"- **Source health (7d)**: No enabled sources skipped {threshold}+ days "
            f"across {_plural(health['diagnostics_days_observed'], 'observed diagnostic day')}."
        )

    lines.extend(["", "</details>"])
    return "\n".join(lines)
