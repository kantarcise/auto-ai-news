"""Versioned, sanitized briefing.json intermediate contract for daily reports."""

from __future__ import annotations

import datetime as dt
import json
import math
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any

from scripts.generate_report import canonicalize_url
from scripts.model_assessment import ANSWER_OPTIONS, ARTICLE_TYPES, PROVENANCES
from scripts.publication_history import RECEIPT, validate_receipt

SCHEMA_VERSION = 1
VALID_SELECTIONS = frozenset({"model-assisted", "rules", "rules-fallback"})
VALID_CATEGORIES = frozenset(
    {"frontier_lab", "research", "engineering", "commentary", "other"}
)
VALID_CONTENT_PROVENANCES = frozenset(
    {
        "rss_content",
        "atom_content",
        "summary",
        "article_body",
        "extracted_body",
        "partial_body",
        "missing",
        "unavailable",
    }
)
VALID_EVIDENCE_PROVENANCES = frozenset(PROVENANCES | {"unavailable"})
VALID_COMPLETENESS = frozenset({"unknown", "partial", "full"})
REQUIRED_TOP_LEVEL_KEYS = frozenset(
    {
        "schema_version",
        "generated_at",
        "report_date",
        "lookback_hours",
        "selection",
        "model",
        "policy",
        "history_enabled",
        "stories",
        "catch_up",
        "previous_report_dates",
        "legacy_release_count",
        "diagnostics",
        "receipt_urls",
    }
)
REQUIRED_STORY_KEYS = frozenset(
    {
        "id",
        "rank",
        "title",
        "url",
        "canonical_url",
        "source",
        "publisher",
        "category",
        "published",
        "rank_score",
        "stars",
        "word_count",
        "read_minutes",
        "content_provenance",
        "evidence_stats",
        "answers",
        "alternate_coverage",
        "clairic_detail",
        "title_gloss",
    }
)


def _require_non_bool_int(value: Any, name: str, *, minimum: int | None = None) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _validate_http_url(value: Any, name: str) -> str:
    url = _require_non_empty_str(value, name)
    if any(char.isspace() or not char.isprintable() for char in url):
        raise ValueError(f"{name} must not contain whitespace or control characters")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{name} must be an http(s) URL")
    return url


def _validate_utc_timestamp(value: Any, name: str) -> dt.datetime:
    text = _require_non_empty_str(value, name)
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = dt.datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid ISO-8601 UTC timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    if parsed.utcoffset() != dt.timedelta(0):
        raise ValueError(f"{name} must be in UTC")
    return parsed


def _normalize_to_utc_iso(value: Any, name: str) -> str:
    text = _require_non_empty_str(value, name)
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = dt.datetime.fromisoformat(iso)
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return parsed.astimezone(dt.UTC).isoformat()


def _validate_iso_date(value: Any, name: str) -> dt.date:
    text = _require_non_empty_str(value, name)
    try:
        parsed = dt.date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid YYYY-MM-DD date") from exc
    if parsed.isoformat() != text:
        raise ValueError(f"{name} must be YYYY-MM-DD")
    return parsed


def _validate_evidence_stats(stats: Any, prefix: str) -> None:
    if stats is None:
        return
    if not isinstance(stats, dict):
        raise TypeError(f"{prefix}.evidence_stats must be a mapping or null")
    if "text" in stats:
        raise ValueError(f"{prefix}.evidence_stats must not contain raw article text")
    expected_keys = {"word_count", "provenance", "completeness", "truncated"}
    if set(stats.keys()) != expected_keys:
        raise ValueError(
            f"{prefix}.evidence_stats keys must match {sorted(expected_keys)}"
        )
    _require_non_bool_int(
        stats["word_count"], f"{prefix}.evidence_stats.word_count", minimum=0
    )
    if stats["provenance"] not in VALID_EVIDENCE_PROVENANCES:
        raise ValueError(f"{prefix}.evidence_stats.provenance is invalid")
    if stats["completeness"] not in VALID_COMPLETENESS:
        raise ValueError(f"{prefix}.evidence_stats.completeness is invalid")
    if type(stats["truncated"]) is not bool:
        raise ValueError(f"{prefix}.evidence_stats.truncated must be a boolean")


def _validate_answers(answers: Any, prefix: str, *, selection: str) -> None:
    if answers is None:
        return
    if selection != "model-assisted":
        raise ValueError(f"{prefix}.answers must be null when selection is {selection}")
    if not isinstance(answers, dict):
        raise TypeError(f"{prefix}.answers must be a mapping or null")
    expected_keys = {"ai_subject", "engineering_detail", "article_type"}
    if set(answers.keys()) != expected_keys:
        raise ValueError(f"{prefix}.answers keys must match {sorted(expected_keys)}")
    if answers["ai_subject"] not in ANSWER_OPTIONS:
        raise ValueError(f"{prefix}.answers.ai_subject is invalid")
    if answers["engineering_detail"] not in ANSWER_OPTIONS:
        raise ValueError(f"{prefix}.answers.engineering_detail is invalid")
    if answers["article_type"] not in ARTICLE_TYPES:
        raise ValueError(f"{prefix}.answers.article_type is invalid")


def _validate_clairic_detail(detail: Any, prefix: str) -> None:
    if detail is None:
        return
    if not isinstance(detail, dict):
        raise TypeError(f"{prefix}.clairic_detail must be a mapping or null")
    if set(detail.keys()) != {"text", "english_rendering"}:
        raise ValueError(
            f"{prefix}.clairic_detail must contain only text and english_rendering"
        )
    _require_non_empty_str(detail["text"], f"{prefix}.clairic_detail.text")
    if type(detail["english_rendering"]) is not bool:
        raise ValueError(f"{prefix}.clairic_detail.english_rendering must be a boolean")


def _validate_story(story: Any, index: int, *, selection: str) -> None:
    prefix = f"stories[{index}]"
    if not isinstance(story, dict):
        raise TypeError(f"{prefix} must be a mapping")
    keys = set(story.keys())
    if keys != REQUIRED_STORY_KEYS:
        missing = sorted(REQUIRED_STORY_KEYS - keys)
        extra = sorted(keys - REQUIRED_STORY_KEYS)
        raise ValueError(
            f"{prefix} keys mismatch (missing={missing}, unexpected={extra})"
        )
    if story["id"] is not None:
        _require_non_bool_int(story["id"], f"{prefix}.id", minimum=0)
    _require_non_bool_int(story["rank"], f"{prefix}.rank", minimum=1)
    _require_non_empty_str(story["title"], f"{prefix}.title")
    url = _validate_http_url(story["url"], f"{prefix}.url")
    canonical = _validate_http_url(story["canonical_url"], f"{prefix}.canonical_url")
    if canonical != canonicalize_url(url):
        raise ValueError(f"{prefix}.canonical_url does not match canonicalize_url(url)")
    _require_non_empty_str(story["source"], f"{prefix}.source")
    _require_non_empty_str(story["publisher"], f"{prefix}.publisher")
    if story["category"] not in VALID_CATEGORIES:
        raise ValueError(f"{prefix}.category is invalid")
    if story["published"] is not None:
        _validate_utc_timestamp(story["published"], f"{prefix}.published")
    score = story["rank_score"]
    if (
        type(score) not in (int, float)
        or not math.isfinite(score)
        or not -1_000_000 < score < 1_000_000
    ):
        raise ValueError(f"{prefix}.rank_score must be a finite number")
    stars = _require_non_bool_int(story["stars"], f"{prefix}.stars", minimum=1)
    if stars > 5:
        raise ValueError(f"{prefix}.stars must be between 1 and 5")
    _require_non_bool_int(story["word_count"], f"{prefix}.word_count", minimum=0)
    if story["read_minutes"] is not None:
        _require_non_bool_int(
            story["read_minutes"], f"{prefix}.read_minutes", minimum=1
        )
    if story["content_provenance"] not in VALID_CONTENT_PROVENANCES:
        raise ValueError(f"{prefix}.content_provenance is invalid")
    _validate_evidence_stats(story["evidence_stats"], prefix)
    _validate_answers(story["answers"], prefix, selection=selection)
    alternates = story["alternate_coverage"]
    if not isinstance(alternates, list):
        raise TypeError(f"{prefix}.alternate_coverage must be a list")
    for alt_idx, alt in enumerate(alternates):
        if not isinstance(alt, dict) or set(alt.keys()) != {"source", "url"}:
            raise ValueError(
                f"{prefix}.alternate_coverage[{alt_idx}] must have source and url"
            )
        _require_non_empty_str(
            alt["source"], f"{prefix}.alternate_coverage[{alt_idx}].source"
        )
        _validate_http_url(alt["url"], f"{prefix}.alternate_coverage[{alt_idx}].url")
    _validate_clairic_detail(story["clairic_detail"], prefix)
    if story["title_gloss"] is not None:
        _require_non_empty_str(story["title_gloss"], f"{prefix}.title_gloss")


OPTIONAL_TOP_LEVEL_KEYS = frozenset({"minimal"})


def validate_briefing(data: Any) -> dict[str, Any]:
    """Validate a briefing.json payload and return it if valid."""
    if not isinstance(data, dict):
        raise TypeError("briefing must be a mapping")
    keys = set(data.keys())
    missing = sorted(REQUIRED_TOP_LEVEL_KEYS - keys)
    extra = sorted(keys - REQUIRED_TOP_LEVEL_KEYS - OPTIONAL_TOP_LEVEL_KEYS)
    if missing or extra:
        raise ValueError(
            f"briefing keys mismatch (missing={missing}, unexpected={extra})"
        )
    if "minimal" in data and type(data["minimal"]) is not bool:
        raise ValueError("minimal must be a boolean")
    if (
        _require_non_bool_int(data["schema_version"], "schema_version")
        != SCHEMA_VERSION
    ):
        raise ValueError(
            f"Unsupported briefing schema_version: {data['schema_version']}"
        )
    _validate_utc_timestamp(data["generated_at"], "generated_at")
    _validate_iso_date(data["report_date"], "report_date")
    _require_non_bool_int(data["lookback_hours"], "lookback_hours", minimum=1)
    selection = data["selection"]
    if selection not in VALID_SELECTIONS:
        raise ValueError(f"Invalid selection mode: {selection}")
    if selection == "model-assisted":
        _require_non_empty_str(data["model"], "model")
        _require_non_empty_str(data["policy"], "policy")
    else:
        if data["model"] is not None:
            raise ValueError(f"model must be null when selection is {selection}")
        if data["policy"] is not None:
            raise ValueError(f"policy must be null when selection is {selection}")
    if type(data["history_enabled"]) is not bool:
        raise ValueError("history_enabled must be a boolean")

    stories = data["stories"]
    if not isinstance(stories, list):
        raise TypeError("stories must be a list")
    seen_canonical: set[str] = set()
    seen_ids: set[int] = set()
    for index, story in enumerate(stories):
        _validate_story(story, index, selection=selection)
        if story["rank"] != index + 1:
            raise ValueError(
                f"stories[{index}].rank must be sequential ({index + 1}, got {story['rank']})"
            )
        if story["canonical_url"] in seen_canonical:
            raise ValueError(
                f"Duplicate canonical_url in stories: {story['canonical_url']}"
            )
        seen_canonical.add(story["canonical_url"])
        if story["id"] is not None:
            if story["id"] in seen_ids:
                raise ValueError(f"Duplicate story id: {story['id']}")
            seen_ids.add(story["id"])

    catch_up = data["catch_up"]
    if not isinstance(catch_up, list):
        raise TypeError("catch_up must be a list")
    seen_catch_up: set[str] = set()
    for index, entry in enumerate(catch_up):
        prefix = f"catch_up[{index}]"
        if not isinstance(entry, dict):
            raise TypeError(f"{prefix} must be a mapping")
        expected = {
            "title",
            "url",
            "canonical_url",
            "source",
            "published",
            "previous_report_date",
        }
        if set(entry.keys()) != expected:
            raise ValueError(f"{prefix} keys must match {sorted(expected)}")
        _require_non_empty_str(entry["title"], f"{prefix}.title")
        url = _validate_http_url(entry["url"], f"{prefix}.url")
        canonical = _validate_http_url(
            entry["canonical_url"], f"{prefix}.canonical_url"
        )
        if canonical != canonicalize_url(url):
            raise ValueError(f"{prefix}.canonical_url does not match url")
        if canonical in seen_catch_up:
            raise ValueError(f"Duplicate canonical_url in catch_up: {canonical}")
        seen_catch_up.add(canonical)
        _require_non_empty_str(entry["source"], f"{prefix}.source")
        if entry["published"] is not None:
            _validate_utc_timestamp(entry["published"], f"{prefix}.published")
        _validate_iso_date(
            entry["previous_report_date"], f"{prefix}.previous_report_date"
        )

    previous_dates = data["previous_report_dates"]
    if not isinstance(previous_dates, list):
        raise TypeError("previous_report_dates must be a list")
    for index, day in enumerate(previous_dates):
        _validate_iso_date(day, f"previous_report_dates[{index}]")

    _require_non_bool_int(
        data["legacy_release_count"], "legacy_release_count", minimum=0
    )

    diagnostics = data["diagnostics"]
    if not isinstance(diagnostics, list):
        raise TypeError("diagnostics must be a list")
    for index, diag in enumerate(diagnostics):
        if not isinstance(diag, dict) or set(diag.keys()) != {"source", "message"}:
            raise ValueError(f"diagnostics[{index}] must have source and message")
        _require_non_empty_str(diag["source"], f"diagnostics[{index}].source")
        _require_non_empty_str(diag["message"], f"diagnostics[{index}].message")

    receipt_urls = data["receipt_urls"]
    if not isinstance(receipt_urls, list):
        raise TypeError("receipt_urls must be a list")
    for index, url in enumerate(receipt_urls):
        validated = _validate_http_url(url, f"receipt_urls[{index}]")
        if validated != canonicalize_url(validated):
            raise ValueError(f"receipt_urls[{index}] must be canonical")

    return data


def _evidence_stats_from_row(row: dict[str, Any]) -> dict[str, Any] | None:
    evidence = row.get("article_evidence")
    if not isinstance(evidence, dict):
        return None
    text = evidence.get("text")
    word_count = len(text.split()) if isinstance(text, str) else 0
    return {
        "word_count": word_count,
        "provenance": evidence.get("provenance", "unavailable"),
        "completeness": evidence.get("completeness", "unknown"),
        "truncated": bool(evidence.get("truncated", False)),
    }


def build_briefing_from_comparison(
    snapshot: dict[str, Any],
    result: dict[str, Any],
    *,
    selection: str,
    model: str | None,
    policy: str | None,
    receipt_urls: list[str] | None = None,
) -> dict[str, Any]:
    """Build a validated, sanitized briefing.json dict from frozen capture + comparison result."""
    if selection not in VALID_SELECTIONS:
        raise ValueError(f"Invalid selection mode: {selection}")
    if selection == "model-assisted" and result.get("status") != "complete":
        raise ValueError(
            "selection='model-assisted' requires a completed comparison result"
        )
    use_candidate = selection == "model-assisted"
    selected_rows = (
        result["candidate_selected"] if use_candidate else result["baseline_selected"]
    )
    selected_ids = (
        result["candidate_selected_ids"]
        if use_candidate
        else result["baseline_selected_ids"]
    )
    alt_key = "candidate" if use_candidate else "baseline"
    alt_by_rep: dict[str, list[dict[str, str]]] = {}
    for entry in result.get("alternate_coverage", {}).get(alt_key, []):
        members = entry.get("members")
        if isinstance(members, list):
            alt_by_rep[entry["representative_url"]] = [
                {"source": m["source"], "url": m["url"]} for m in members
            ]

    answers_by_id: dict[int, dict[str, str] | None] = {}
    if use_candidate:
        for decision in result.get("decisions", []):
            key = decision.get("assessment_key")
            ans = result.get("assessments", {}).get(key, {}).get("answers")
            if isinstance(ans, dict):
                answers_by_id[decision["id"]] = {
                    "ai_subject": ans["ai_subject"],
                    "engineering_detail": ans["engineering_detail"],
                    "article_type": ans["article_type"],
                }

    collection = snapshot["collection"]
    stories: list[dict[str, Any]] = []
    for rank, (row_id, meta) in enumerate(
        zip(selected_ids, selected_rows, strict=True), 1
    ):
        _require_non_bool_int(row_id, "selected_ids", minimum=0)
        collection_row = collection[row_id]
        frozen = collection_row["comparison_candidate"]
        url = meta["url"]
        published = (
            _normalize_to_utc_iso(meta["published"], "published")
            if meta.get("published") is not None
            else None
        )
        stories.append(
            {
                "id": row_id,
                "rank": rank,
                "title": meta["title"],
                "url": url,
                "canonical_url": canonicalize_url(url),
                "source": meta["source"],
                "publisher": meta["publisher"],
                "category": meta["category"],
                "published": published,
                "rank_score": frozen["rank_score"],
                "stars": frozen["stars"],
                "word_count": frozen["word_count"],
                "read_minutes": frozen["read_minutes"],
                "content_provenance": frozen["content_provenance"],
                "evidence_stats": _evidence_stats_from_row(collection_row),
                "answers": answers_by_id.get(row_id) if use_candidate else None,
                "alternate_coverage": alt_by_rep.get(url, []),
                "clairic_detail": None,
                "title_gloss": None,
            }
        )

    generated_iso = _normalize_to_utc_iso(snapshot["captured_at"], "captured_at")
    report_date = dt.datetime.fromisoformat(generated_iso).date().isoformat()

    history = snapshot.get("publication_history")
    history_enabled = history is not None
    history_map = history or {}

    catch_up_by_canonical: dict[str, dict[str, Any]] = {}
    for item in snapshot.get("previously_included", []):
        canonical = canonicalize_url(item["url"])
        pub_raw = item.get("published")
        pub_utc = (
            _normalize_to_utc_iso(pub_raw, "previously_included.published")
            if pub_raw is not None
            else None
        )
        candidate_entry = {
            "title": item["title"],
            "url": item["url"],
            "canonical_url": canonical,
            "source": item["source"],
            "published": pub_utc,
            "previous_report_date": item["previous_report_date"],
        }
        existing = catch_up_by_canonical.get(canonical)
        if (
            existing is None
            or candidate_entry["previous_report_date"]
            > existing["previous_report_date"]
        ):
            catch_up_by_canonical[canonical] = candidate_entry
    catch_up = list(catch_up_by_canonical.values())

    raw_diags = result.get("diagnostics", {}).get(alt_key, [])
    diagnostics = []
    for src, msg in raw_diags:
        if history_enabled and msg.startswith("Selection: Previously published on "):
            continue
        clean_msg = (
            msg.strip() if isinstance(msg, str) and msg.strip() else "Unavailable."
        )
        diagnostics.append({"source": src, "message": clean_msg})

    legacy_release_count = _require_non_bool_int(
        history_map.get("legacy_release_count", 0),
        "legacy_release_count",
        minimum=0,
    )

    if receipt_urls is None:
        collected_urls = [story["canonical_url"] for story in stories]
        for story in stories:
            collected_urls.extend(
                canonicalize_url(alt["url"]) for alt in story["alternate_coverage"]
            )
        final_receipt_urls = sorted(set(collected_urls))
    else:
        final_receipt_urls = sorted(
            {canonicalize_url(url) for url in receipt_urls if url}
        )

    briefing = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_iso,
        "report_date": report_date,
        "lookback_hours": snapshot["lookback_hours"],
        "selection": selection,
        "model": model if use_candidate else None,
        "policy": policy if use_candidate else None,
        "history_enabled": history_enabled,
        "stories": stories,
        "catch_up": catch_up,
        "previous_report_dates": list(history_map.get("report_dates", [])),
        "legacy_release_count": legacy_release_count,
        "diagnostics": diagnostics,
        "receipt_urls": final_receipt_urls,
    }
    return validate_briefing(briefing)


def build_minimal_briefing(
    baseline_text: str,
    *,
    selection: str,
    model: str | None = None,
    policy: str | None = None,
    generated_at: dt.datetime | None = None,
    lookback_hours: int = 72,
) -> dict[str, Any]:
    """Build a valid minimal briefing when no frozen snapshot is available."""
    if generated_at is not None:
        if generated_at.tzinfo is None or generated_at.utcoffset() is None:
            raise ValueError("generated_at must be timezone-aware")
        now = generated_at.astimezone(dt.UTC)
    else:
        now = dt.datetime.now(dt.UTC)
    report_date = now.date().isoformat()
    receipt_urls: list[str] = []
    history_enabled = False
    receipts = RECEIPT.findall(baseline_text)
    if len(receipts) == 1:
        try:
            receipt = validate_receipt(json.loads(receipts[0]))
            report_date = receipt["report_date"]
            receipt_urls = sorted(
                {canonicalize_url(url) for url in receipt["urls"] if url}
            )
            history_enabled = True
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            pass
    return validate_briefing(
        {
            "schema_version": SCHEMA_VERSION,
            "generated_at": now.isoformat(),
            "report_date": report_date,
            "lookback_hours": lookback_hours,
            "selection": selection,
            "model": model if selection == "model-assisted" else None,
            "policy": policy if selection == "model-assisted" else None,
            "history_enabled": history_enabled,
            "stories": [],
            "catch_up": [],
            "previous_report_dates": [],
            "legacy_release_count": 0,
            "diagnostics": [],
            "receipt_urls": receipt_urls,
            "minimal": True,
        }
    )


def load_briefing(path: Path | str) -> dict[str, Any]:
    return validate_briefing(json.loads(Path(path).read_text(encoding="utf-8")))


def write_briefing(path: Path | str, data: dict[str, Any]) -> None:
    target = Path(path)
    validated = validate_briefing(data)
    serialized = (
        json.dumps(validated, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=target.parent, delete=False
    ) as tmp:
        tmp_path = Path(tmp.name)
        try:
            tmp.write(serialized)
            tmp.close()
            tmp_path.replace(target)
        finally:
            tmp_path.unlink(missing_ok=True)
