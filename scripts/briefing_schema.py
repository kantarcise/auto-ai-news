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
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{name} must be an http(s) URL")
    return url


def _validate_aware_iso_timestamp(value: Any, name: str) -> dt.datetime:
    text = _require_non_empty_str(value, name)
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return parsed


def _validate_iso_date(value: Any, name: str) -> dt.date:
    text = _require_non_empty_str(value, name)
    if len(text) != 10:
        raise ValueError(f"{name} must be YYYY-MM-DD")
    try:
        return dt.date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid YYYY-MM-DD date") from exc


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


def _validate_answers(answers: Any, prefix: str) -> None:
    if answers is None:
        return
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


def _validate_story(story: Any, index: int) -> None:
    prefix = f"stories[{index}]"
    if not isinstance(story, dict):
        raise TypeError(f"{prefix} must be a mapping")
    missing = REQUIRED_STORY_KEYS - set(story.keys())
    if missing:
        raise ValueError(f"{prefix} missing keys: {sorted(missing)}")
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
        _validate_aware_iso_timestamp(story["published"], f"{prefix}.published")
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
    _validate_answers(story["answers"], prefix)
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


def validate_briefing(data: Any) -> dict[str, Any]:
    """Validate a briefing.json payload and return it if valid."""
    if not isinstance(data, dict):
        raise TypeError("briefing must be a mapping")
    missing = REQUIRED_TOP_LEVEL_KEYS - set(data.keys())
    if missing:
        raise ValueError(f"briefing missing required keys: {sorted(missing)}")
    if (
        _require_non_bool_int(data["schema_version"], "schema_version")
        != SCHEMA_VERSION
    ):
        raise ValueError(
            f"Unsupported briefing schema_version: {data['schema_version']}"
        )
    _validate_aware_iso_timestamp(data["generated_at"], "generated_at")
    _validate_iso_date(data["report_date"], "report_date")
    _require_non_bool_int(data["lookback_hours"], "lookback_hours", minimum=1)
    if data["selection"] not in VALID_SELECTIONS:
        raise ValueError(f"Invalid selection mode: {data['selection']}")
    if data["model"] is not None:
        _require_non_empty_str(data["model"], "model")
    if data["policy"] is not None:
        _require_non_empty_str(data["policy"], "policy")

    stories = data["stories"]
    if not isinstance(stories, list):
        raise TypeError("stories must be a list")
    for index, story in enumerate(stories):
        _validate_story(story, index)

    catch_up = data["catch_up"]
    if not isinstance(catch_up, list):
        raise TypeError("catch_up must be a list")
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
        _require_non_empty_str(entry["source"], f"{prefix}.source")
        if entry["published"] is not None:
            _validate_aware_iso_timestamp(entry["published"], f"{prefix}.published")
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
        _validate_http_url(url, f"receipt_urls[{index}]")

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
    use_candidate = selection == "model-assisted" and result.get("status") == "complete"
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

    stories: list[dict[str, Any]] = []
    for rank, (row_id, meta) in enumerate(
        zip(selected_ids, selected_rows, strict=True), 1
    ):
        collection_row = snapshot["collection"][row_id]
        frozen = collection_row["comparison_candidate"]
        url = meta["url"]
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
                "published": meta["published"],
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

    generated_dt = _validate_aware_iso_timestamp(
        snapshot["captured_at"], "captured_at"
    ).astimezone(dt.UTC)
    report_date = generated_dt.date().isoformat()

    history = snapshot.get("publication_history") or {}
    catch_up: list[dict[str, Any]] = []
    for item in snapshot.get("previously_included", []):
        catch_up.append(
            {
                "title": item["title"],
                "url": item["url"],
                "canonical_url": canonicalize_url(item["url"]),
                "source": item["source"],
                "published": item.get("published"),
                "previous_report_date": item["previous_report_date"],
            }
        )

    raw_diags = result.get("diagnostics", {}).get(alt_key, [])
    diagnostics = [{"source": src, "message": msg} for src, msg in raw_diags]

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
        "generated_at": generated_dt.isoformat(),
        "report_date": report_date,
        "lookback_hours": snapshot["lookback_hours"],
        "selection": selection,
        "model": model if use_candidate else None,
        "policy": policy if use_candidate else None,
        "stories": stories,
        "catch_up": catch_up,
        "previous_report_dates": list(history.get("report_dates", [])),
        "legacy_release_count": int(history.get("legacy_release_count", 0)),
        "diagnostics": diagnostics,
        "receipt_urls": final_receipt_urls,
    }
    return validate_briefing(briefing)


def build_minimal_briefing(
    baseline_text: str,
    *,
    selection: str,
    generated_at: dt.datetime | None = None,
    lookback_hours: int = 72,
) -> dict[str, Any]:
    """Build a valid fallback/rules briefing when no frozen snapshot is available."""
    now = (generated_at or dt.datetime.now(dt.UTC)).astimezone(dt.UTC)
    report_date = now.date().isoformat()
    receipt_urls: list[str] = []
    receipts = RECEIPT.findall(baseline_text)
    if len(receipts) == 1:
        try:
            receipt = validate_receipt(json.loads(receipts[0]))
            report_date = receipt["report_date"]
            receipt_urls = sorted(
                {canonicalize_url(url) for url in receipt["urls"] if url}
            )
        except (ValueError, KeyError, TypeError, json.JSONDecodeError):
            pass
    return validate_briefing(
        {
            "schema_version": SCHEMA_VERSION,
            "generated_at": now.isoformat(),
            "report_date": report_date,
            "lookback_hours": lookback_hours,
            "selection": selection,
            "model": None,
            "policy": None,
            "stories": [],
            "catch_up": [],
            "previous_report_dates": [],
            "legacy_release_count": 0,
            "diagnostics": [],
            "receipt_urls": receipt_urls,
        }
    )


def load_briefing(path: Path) -> dict[str, Any]:
    return validate_briefing(json.loads(path.read_text(encoding="utf-8")))


def write_briefing(path: Path, data: dict[str, Any]) -> None:
    validated = validate_briefing(data)
    serialized = json.dumps(validated, indent=2, ensure_ascii=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as tmp:
        tmp_path = Path(tmp.name)
        try:
            tmp.write(serialized)
            tmp.close()
            tmp_path.replace(path)
        finally:
            tmp_path.unlink(missing_ok=True)
