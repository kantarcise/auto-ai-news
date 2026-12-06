"""Compute and render the deterministic Daily AI Pulse header from briefing.json.

This module uses only the Python standard library and makes zero model or network
calls. Day classifications are transparent heuristic counts, never editorial
quality grades.

Classification precedence (evaluated top-to-bottom):
1. ``Major Launch Day``: >= 3 stories classified as research/model releases OR
   >= 2 qualifying frontier-lab releases (can trigger even on a focused launch
   day with < 8 total stories).
2. ``Engineering-Heavy Day``: >= 5 total stories AND >= 40% of stories have
   concrete engineering detail or technical-explanation classification.
3. ``Quiet Day``: < 8 total stories (including 0-story empty briefings).
4. ``Steady Briefing``: all other normal-volume days (>= 8 stories).
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
from pathlib import Path
from typing import Any

try:
    from scripts.briefing_schema import load_briefing, validate_briefing
except ModuleNotFoundError:
    from briefing_schema import load_briefing, validate_briefing

MAJOR_LAUNCH_RELEASE_THRESHOLD = 3
MAJOR_LAUNCH_FRONTIER_RELEASE_THRESHOLD = 2
ENGINEERING_HEAVY_MIN_STORIES = 5
ENGINEERING_HEAVY_MIN_NUMERATOR = 2  # 2/5 == 40%
ENGINEERING_HEAVY_MIN_DENOMINATOR = 5
QUIET_DAY_MAX_EXCLUSIVE = 8
TOP_READING_LIMIT = 5

DAY_MODE_MAJOR_LAUNCH = "Major Launch Day"
DAY_MODE_ENGINEERING_HEAVY = "Engineering-Heavy Day"
DAY_MODE_QUIET = "Quiet Day"
DAY_MODE_STEADY = "Steady Briefing"

# Rules-only / fallback title heuristics used when model-assisted answers are absent.
_RELEASE_TITLE_RE = re.compile(
    r"\b(?:"
    r"introducing|"
    r"announcing|"
    r"launching|"
    r"unveiling|"
    r"releasing|"
    r"released|"
    r"open[- ]?sourcing|"
    r"open[- ]?weights?|"
    r"model card|"
    r"technical report|"
    r"new (?:frontier |open |vision-language |reasoning |foundation )?model|"
    r"open (?:vision-language |reasoning |foundation )?model|"
    r"welcome [a-z0-9][a-z0-9._-]*"
    r")\b",
    re.IGNORECASE,
)
_GATEWAY_AVAILABILITY_RE = re.compile(
    r"\bnow available on\b",
    re.IGNORECASE,
)
_ENGINEERING_TITLE_RE = re.compile(
    r"\b(?:"
    r"architecture|"
    r"benchmarks?|"
    r"benchmarking|"
    r"cache|"
    r"compiler|"
    r"cuda|"
    r"debug(?:ging)?|"
    r"deploy(?:ment|ing)?|"
    r"distributed|"
    r"encoder|"
    r"gpu|"
    r"implementation|"
    r"inference|"
    r"kernel|"
    r"kv[- ]?cache|"
    r"latency|"
    r"memory|"
    r"optimiz(?:ation|ing)|"
    r"p2p|"
    r"pipeline|"
    r"profiling|"
    r"quantiz(?:ation|ing)|"
    r"routing|"
    r"runtime|"
    r"scaling|"
    r"scheduler|"
    r"serving|"
    r"simt|"
    r"systems?|"
    r"throughput|"
    r"tile|"
    r"training|"
    r"walkthrough|"
    r"how (?:to|we) (?:build|built|implement|deploy|scale|train|serve|optimize)|"
    r"under the hood|"
    r"deep dive"
    r")\b",
    re.IGNORECASE,
)


def _normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _escape_markdown_text(value: Any) -> str:
    """Escape external text for safe inline Markdown rendering."""
    cleaned = html.escape(_normalize_space(str(value)), quote=False)
    return re.sub(r"([\\`*_\[\]|~#])", r"\\\1", cleaned)


def _pluralize(count: int, singular: str, plural: str | None = None) -> str:
    word = singular if count == 1 else (plural or f"{singular}s")
    return f"{count} {word}"


def _classify_story_signals(
    story: dict[str, Any], *, use_model_answers: bool
) -> tuple[bool, bool, bool]:
    """Return ``(is_release, is_frontier_lab_release, is_engineering)`` for one story."""
    category = story.get("category", "other")
    answers = story.get("answers")

    if use_model_answers and isinstance(answers, dict):
        article_type = answers.get("article_type")
        engineering_detail = answers.get("engineering_detail")
        is_release = article_type == "research or model release"
        is_frontier_lab_release = category == "frontier_lab" and is_release
        is_engineering = (
            engineering_detail == "yes" or article_type == "technical explanation"
        )
        return is_release, is_frontier_lab_release, is_engineering

    title = story.get("title", "")
    is_gateway_changelog = bool(_GATEWAY_AVAILABILITY_RE.search(title))
    has_release_cue = bool(_RELEASE_TITLE_RE.search(title)) and not is_gateway_changelog
    is_release = has_release_cue
    is_frontier_lab_release = category == "frontier_lab" and is_release
    is_engineering = category == "engineering" or bool(
        _ENGINEERING_TITLE_RE.search(title)
    )
    return is_release, is_frontier_lab_release, is_engineering


_BODY_PROVENANCES = frozenset({"article_body", "extracted_body", "partial_body"})


def _is_partial_body_reading_time(story: dict[str, Any]) -> bool:
    """Return True when a story's numeric reading time is a partial-body lower bound."""
    provenance = story.get("content_provenance")
    if provenance == "partial_body":
        return True
    if provenance in _BODY_PROVENANCES:
        evidence = story.get("evidence_stats")
        if isinstance(evidence, dict) and (
            evidence.get("completeness") == "partial"
            or evidence.get("truncated") is True
        ):
            return True
    return False


def _compute_top_reading_time(
    stories: list[dict[str, Any]], limit: int = TOP_READING_LIMIT
) -> dict[str, Any]:
    ordered = sorted(stories, key=lambda item: item["rank"])
    top_stories = ordered[:limit]
    considered = len(top_stories)
    if considered == 0:
        return {
            "considered_stories": 0,
            "known_count": 0,
            "unknown_count": 0,
            "partial_body_count": 0,
            "is_lower_bound": False,
            "total_minutes": None,
            "status": "empty",
        }

    known_stories = [
        story
        for story in top_stories
        if type(story.get("read_minutes")) is int and story["read_minutes"] >= 1
    ]
    known_count = len(known_stories)
    unknown_count = considered - known_count
    partial_body_count = sum(
        1 for story in known_stories if _is_partial_body_reading_time(story)
    )

    if known_count == 0:
        status = "unknown"
        total_minutes: int | None = None
        is_lower_bound = False
    elif known_count == considered:
        total_minutes = sum(story["read_minutes"] for story in known_stories)
        is_lower_bound = partial_body_count > 0
        status = "lower_bound" if is_lower_bound else "complete"
    else:
        status = "partial"
        total_minutes = sum(story["read_minutes"] for story in known_stories)
        is_lower_bound = True

    return {
        "considered_stories": considered,
        "known_count": known_count,
        "unknown_count": unknown_count,
        "partial_body_count": partial_body_count,
        "is_lower_bound": is_lower_bound,
        "total_minutes": total_minutes,
        "status": status,
    }


def _classify_day_mode(
    *,
    total_stories: int,
    release_count: int,
    frontier_lab_release_count: int,
    engineering_count: int,
) -> tuple[str, str]:
    """Apply deterministic day-mode classification in documented precedence order."""
    if (
        release_count >= MAJOR_LAUNCH_RELEASE_THRESHOLD
        or frontier_lab_release_count >= MAJOR_LAUNCH_FRONTIER_RELEASE_THRESHOLD
    ):
        if frontier_lab_release_count > 0:
            reason = (
                f"{_pluralize(release_count, 'research or model release')} "
                f"(including {frontier_lab_release_count} from frontier labs)"
            )
        else:
            reason = _pluralize(release_count, "research or model release")
        return DAY_MODE_MAJOR_LAUNCH, reason

    if (
        total_stories >= ENGINEERING_HEAVY_MIN_STORIES
        and engineering_count * ENGINEERING_HEAVY_MIN_DENOMINATOR
        >= total_stories * ENGINEERING_HEAVY_MIN_NUMERATOR
    ):
        pct = round((engineering_count / total_stories) * 100)
        reason = (
            f"{engineering_count} of {total_stories} stories ({pct}%) "
            f"with engineering detail or technical explanation"
        )
        return DAY_MODE_ENGINEERING_HEAVY, reason

    if total_stories < QUIET_DAY_MAX_EXCLUSIVE:
        reason = f"fewer than {QUIET_DAY_MAX_EXCLUSIVE} new stories"
        return DAY_MODE_QUIET, reason

    reason = (
        f"normal volume ({_pluralize(total_stories, 'new story', 'new stories')}) "
        f"below launch and engineering-heavy thresholds"
    )
    return DAY_MODE_STEADY, reason


def compute_pulse(briefing: dict[str, Any]) -> dict[str, Any]:
    """Compute a deterministic Daily AI Pulse summary from a validated briefing."""
    validated = validate_briefing(briefing)
    stories = validated["stories"]
    selection = validated["selection"]
    use_model_answers = selection == "model-assisted"

    release_count = 0
    frontier_lab_release_count = 0
    engineering_count = 0

    pillar_releases = 0
    pillar_engineering = 0
    pillar_analysis_other = 0

    publishers: set[str] = set()
    used_model_signals = False

    for story in stories:
        publisher = _normalize_space(story["publisher"])
        if publisher:
            publishers.add(publisher.casefold())

        story_has_answers = use_model_answers and isinstance(story.get("answers"), dict)
        if story_has_answers:
            used_model_signals = True

        is_release, is_frontier_lab_release, is_engineering = _classify_story_signals(
            story, use_model_answers=story_has_answers
        )

        if is_release:
            release_count += 1
        if is_frontier_lab_release:
            frontier_lab_release_count += 1
        if is_engineering:
            engineering_count += 1

        # Mutually exclusive pillar partition summing to total_stories.
        if is_release:
            pillar_releases += 1
        elif is_engineering:
            pillar_engineering += 1
        else:
            pillar_analysis_other += 1

    total_stories = len(stories)
    engineering_share = (
        round(engineering_count / total_stories, 4) if total_stories > 0 else 0.0
    )

    day_mode, day_mode_reason = _classify_day_mode(
        total_stories=total_stories,
        release_count=release_count,
        frontier_lab_release_count=frontier_lab_release_count,
        engineering_count=engineering_count,
    )

    signal_basis = (
        "model-assisted"
        if (use_model_answers and (used_model_signals or total_stories == 0))
        else "rules-heuristic"
    )

    return {
        "report_date": validated["report_date"],
        "selection": selection,
        "signal_basis": signal_basis,
        "day_mode": day_mode,
        "day_mode_reason": day_mode_reason,
        "total_stories": total_stories,
        "unique_publishers": len(publishers),
        "catch_up_count": len(validated["catch_up"]),
        "pillars": {
            "releases": pillar_releases,
            "engineering": pillar_engineering,
            "analysis_other": pillar_analysis_other,
        },
        "signals": {
            "release_count": release_count,
            "frontier_lab_release_count": frontier_lab_release_count,
            "engineering_count": engineering_count,
            "engineering_share": engineering_share,
        },
        "top_reading_time": _compute_top_reading_time(stories),
    }


def _format_top_reading_time(top_reading_time: dict[str, Any]) -> str:
    status = top_reading_time.get("status", "unknown")
    considered = int(top_reading_time.get("considered_stories", 0))
    known = int(top_reading_time.get("known_count", 0))
    unknown = int(top_reading_time.get("unknown_count", max(considered - known, 0)))
    partial_body = int(top_reading_time.get("partial_body_count", 0))
    is_lower_bound = bool(
        top_reading_time.get("is_lower_bound", partial_body > 0 or status == "partial")
    )
    total_minutes = top_reading_time.get("total_minutes")

    if status == "empty" or considered == 0:
        return "0 min (no new stories)"
    if status in {"complete", "lower_bound"} and total_minutes is not None:
        plus = "+" if is_lower_bound else ""
        detail = f"top {_pluralize(considered, 'story', 'stories')}"
        if partial_body > 0:
            detail = f"{detail}; {partial_body} partial body"
        return f"~{int(total_minutes)}{plus} min ({detail})"
    if status == "partial" and total_minutes is not None:
        partial_note = f"; {partial_body} partial body" if partial_body > 0 else ""
        return (
            f"~{int(total_minutes)}+ min (partial: {known} of top {considered} "
            f"with feed reading time; {unknown} unknown{partial_note})"
        )
    return f"Unknown (0 of top {considered} have feed reading time)"


def render_pulse_markdown(pulse: dict[str, Any]) -> str:
    """Render a computed Daily AI Pulse dictionary into safe Markdown."""
    day_mode = _escape_markdown_text(pulse["day_mode"])
    day_mode_reason = _escape_markdown_text(pulse["day_mode_reason"])
    total_stories = int(pulse["total_stories"])
    unique_publishers = int(pulse["unique_publishers"])
    pillars = pulse["pillars"]
    releases = int(pillars["releases"])
    engineering = int(pillars["engineering"])
    analysis_other = int(pillars["analysis_other"])

    selection = _escape_markdown_text(pulse.get("selection", "rules"))
    signal_basis = pulse.get("signal_basis", "rules-heuristic")
    if signal_basis == "model-assisted":
        basis_text = (
            "Heuristic counts from model-assisted article tags "
            "(not editorial quality grades)."
        )
    else:
        basis_text = (
            f"Heuristic counts from source categories and title cues "
            f"({selection} mode; not editorial quality grades)."
        )

    reading_line = _format_top_reading_time(pulse["top_reading_time"])
    volume_phrase = (
        f"{_pluralize(total_stories, 'new story', 'new stories')} "
        f"from {_pluralize(unique_publishers, 'publisher')}"
    )

    lines = [
        f"## Daily AI Pulse — {day_mode}",
        "",
        f"- **Signal:** {day_mode} — {day_mode_reason} across {volume_phrase}.",
        (
            f"- **Mix:** {_pluralize(releases, 'release')} · "
            f"{engineering} engineering · {analysis_other} analysis/other"
        ),
        f"- **Top {TOP_READING_LIMIT} reading time:** {reading_line}",
        (
            f"- **Basis:** {basis_text} "
            "Precedence: Major Launch Day → Engineering-Heavy Day → Quiet Day → Steady Briefing."
        ),
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compute and render the Daily AI Pulse header from briefing.json."
    )
    parser.add_argument("briefing_path", type=Path, help="Path to a briefing.json file")
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the computed pulse dictionary as JSON instead of Markdown",
    )
    args = parser.parse_args(argv)
    pulse = compute_pulse(load_briefing(args.briefing_path))
    if args.json:
        print(json.dumps(pulse, indent=2, ensure_ascii=False))
    else:
        print(render_pulse_markdown(pulse), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
