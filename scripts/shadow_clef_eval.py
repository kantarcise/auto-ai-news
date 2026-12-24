"""Run one challenger Clef model in shadow mode against production status.json.

Reuses the frozen snapshot and production decisions from the same daily run so
the baseline model is never billed twice and published releases stay untouched.
"""

import argparse
import json
import math
from pathlib import Path

from scripts import compare_model_reports as comparison
from scripts.cloudflare_assessment import MODELS
from scripts.generate_report import canonicalize_url, markdown_escape, markdown_link
from scripts.model_assessment import AssessmentError

MODEL_ID_TO_SELECTOR = {model_id: selector for selector, model_id in MODELS.items()}


def _selector_for_model_id(model_id):
    return MODEL_ID_TO_SELECTOR.get(model_id, model_id or "unknown")


def _safe_inline(value):
    return markdown_escape(str(value))


def _safe_code(value):
    return str(value).replace("`", "'").replace("\r", " ").replace("\n", " ")


def _canonical_key(url):
    try:
        return canonicalize_url(url)
    except (TypeError, ValueError):
        return url


def _is_finite_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _validate_inputs(snapshot, production_status):
    if not isinstance(snapshot, dict):
        raise TypeError("snapshot must be a JSON object")
    collection = snapshot.get("collection")
    if not isinstance(collection, list):
        raise TypeError("snapshot.collection must be a list")
    if not isinstance(snapshot.get("captured_at"), str):
        raise TypeError("snapshot.captured_at must be a string")
    if not isinstance(production_status, dict):
        raise TypeError("production_status must be a JSON object")
    if production_status.get("selection") != "model-assisted":
        return
    if production_status.get("failure") is not None:
        raise ValueError("production_status has a failure recorded")
    selected = production_status.get("selected_articles")
    decisions = production_status.get("decisions")
    if not isinstance(selected, list) or not isinstance(decisions, list):
        raise TypeError("selected_articles and decisions must be lists")
    if production_status.get("usage") is not None and not isinstance(
        production_status.get("usage"), dict
    ):
        raise TypeError("production_status.usage must be a dict")
    for item in selected:
        if not isinstance(item, dict) or not isinstance(item.get("url"), str):
            raise TypeError("selected_articles entries must be dicts with url strings")
    seen_ids = set()
    for decision in decisions:
        if not isinstance(decision, dict) or not isinstance(decision.get("url"), str):
            raise TypeError("decision entries must be dicts with url strings")
        answers = decision.get("answers")
        if answers is not None and not isinstance(answers, dict):
            raise TypeError("decision.answers must be a dict or null")
        idx = decision.get("id")
        if type(idx) is not int or not (0 <= idx < len(collection)):
            raise ValueError("decision.id must be a valid integer candidate index")
        if idx in seen_ids:
            raise ValueError("decision.id values must be unique")
        seen_ids.add(idx)
        if collection[idx].get("url") != decision["url"]:
            raise ValueError("decision url does not match snapshot.collection")


def run_shadow_eval(
    snapshot,
    production_status,
    *,
    shadow_model="clef-2",
    provider=None,
    fetch_missing_links=False,
    frozen_links=None,
    link_request_limit=100,
    production=True,
):
    """Evaluate a challenger model against production decisions without modifying output."""
    if shadow_model not in MODELS:
        raise ValueError(f"Unsupported shadow model selector: {shadow_model}")
    _validate_inputs(snapshot, production_status)

    prod_selection = production_status.get("selection")
    prod_model_id = production_status.get("model") or ""
    prod_model = _selector_for_model_id(prod_model_id)
    shadow_model_id = MODELS[shadow_model]
    captured_at = snapshot.get("captured_at")

    if prod_selection != "model-assisted":
        return {
            "status": "skipped",
            "reason": "production_not_model_assisted",
            "captured_at": captured_at,
            "production_selection": prod_selection,
            "production_model": prod_model,
            "production_model_id": prod_model_id,
            "shadow_model": shadow_model,
            "shadow_model_id": shadow_model_id,
        }
    if prod_model_id == shadow_model_id:
        return {
            "status": "skipped",
            "reason": "same_model_as_production",
            "captured_at": captured_at,
            "production_selection": prod_selection,
            "production_model": prod_model,
            "production_model_id": prod_model_id,
            "shadow_model": shadow_model,
            "shadow_model_id": shadow_model_id,
        }

    result = comparison.compare(
        snapshot,
        mode="shadow",
        provider=provider,
        fetch_missing_links=fetch_missing_links,
        frozen_links=frozen_links,
        link_request_limit=link_request_limit,
        production=production,
        model=shadow_model_id,
    )
    return {
        "status": result["status"],
        "reason": None,
        "captured_at": captured_at,
        "production_selection": prod_selection,
        "production_model": prod_model,
        "production_model_id": prod_model_id,
        "production_status": production_status,
        "shadow_model": shadow_model,
        "shadow_model_id": shadow_model_id,
        "shadow_result": result,
    }


def _production_answers_by_key(production_status, snapshot):
    collection = snapshot.get("collection") or []
    answers = {}
    for decision in production_status.get("decisions") or []:
        url = decision.get("url")
        if not isinstance(url, str) or not url:
            continue
        idx = decision.get("id")
        title = ""
        if type(idx) is int and 0 <= idx < len(collection):
            title = collection[idx].get("title", "")
            key = ("id", idx)
        else:
            key = ("url", _canonical_key(url))
        answers[key] = {
            "url": url,
            "title": title,
            "admit": decision.get("candidate_admit"),
            "reason": decision.get("reason", ""),
            "answers": decision.get("answers") or {},
        }
    return answers


def _shadow_answers_by_key(shadow_result):
    answers = {}
    assessments = shadow_result.get("assessments") or {}
    for decision in shadow_result.get("decisions") or []:
        url = decision["url"]
        idx = decision.get("id")
        key = ("id", idx) if type(idx) is int else ("url", _canonical_key(url))
        record = assessments.get(decision.get("assessment_key"), {})
        answers[key] = {
            "url": url,
            "title": decision.get("title", ""),
            "admit": decision.get("candidate_admit"),
            "reason": decision.get("reason", ""),
            "answers": record.get("answers") or {},
        }
    return answers


def _source_for_prod_row(row, snapshot):
    if not snapshot:
        return ""
    collection = snapshot.get("collection") or []
    idx = row.get("id")
    if type(idx) is int and 0 <= idx < len(collection):
        return collection[idx].get("source", "")
    return ""


def _selected_map(rows):
    return {_canonical_key(row["url"]): (i + 1, row) for i, row in enumerate(rows)}


def _format_answers(answers):
    return (
        f"ai={_safe_inline(answers.get('ai_subject'))}, "
        f"eng={_safe_inline(answers.get('engineering_detail'))}, "
        f"type={_safe_inline(answers.get('article_type'))}"
    )


def render_shadow_diff(evaluation, snapshot=None):
    """Render a sanitized Markdown diff comparing production vs shadow model."""
    prod_label = _safe_code(evaluation.get("production_model", "prod"))
    shadow_label = _safe_code(evaluation["shadow_model"])

    if evaluation["status"] == "skipped":
        return "\n".join(
            [
                f"# Shadow evaluation skipped: `{shadow_label}`",
                "",
                f"- **Reason:** `{_safe_code(evaluation['reason'])}`",
                f"- **Production selection:** `{_safe_code(evaluation.get('production_selection') or 'unknown')}`",
                f"- **Production model:** `{prod_label}` (`{_safe_code(evaluation.get('production_model_id') or 'n/a')}`)",
                "",
            ]
        )

    prod_status = evaluation["production_status"]
    shadow_res = evaluation["shadow_result"]
    prod_usage = prod_status.get("usage") or {}
    shadow_usage = shadow_res.get("usage") or {}

    prod_sel = _selected_map(prod_status.get("selected_articles") or [])
    shadow_sel = _selected_map(shadow_res.get("candidate_selected") or [])
    added = [shadow_sel[key] for key in shadow_sel if key not in prod_sel]
    removed = [prod_sel[key] for key in prod_sel if key not in shadow_sel]
    shared = [key for key in shadow_sel if key in prod_sel]

    prod_runtime = prod_status.get("runtime_seconds")
    prod_runtime_str = (
        f"{prod_runtime:.2f}" if _is_finite_number(prod_runtime) else "n/a"
    )
    complete = shadow_res["status"] == "complete"

    lines = [
        f"# Shadow evaluation: prod `{prod_label}` vs shadow `{shadow_label}`",
        "",
        f"- **Snapshot captured at:** `{_safe_code(evaluation['captured_at'])}`",
        f"- **Policy:** `{comparison.POLICY_VERSION}` (shadow only; production release untouched; baseline model not re-run)",
        "",
        "| Metric | "
        + f"prod `{prod_label}` (`{_safe_code(evaluation['production_model_id'])}`)"
        + " | "
        + f"shadow `{shadow_label}` (`{_safe_code(evaluation['shadow_model_id'])}`)"
        + " |",
        "| :--- | ---: | ---: |",
        f"| Status | `complete` | `{_safe_code(shadow_res['status'])}` |",
        f"| Selected stories | {len(prod_sel)} | {len(shadow_sel) if complete else 'n/a'} |",
        f"| Runtime (s) | {prod_runtime_str} | {shadow_res['runtime_seconds']:.2f} |",
        f"| Assessment calls | {prod_usage.get('new_assessment_attempts', 'n/a')} | {shadow_usage.get('new_assessment_attempts', 'n/a')} |",
        f"| Reported input tokens | {prod_usage.get('reported_input_tokens', 'n/a')} | {shadow_usage.get('reported_input_tokens', 'n/a')} |",
        "",
    ]

    if shadow_res.get("failure"):
        lines.extend(
            [
                "## Shadow Failure",
                f"- `{shadow_label}`: `{_safe_code(shadow_res['failure'].get('code', 'unknown'))}`",
                "",
            ]
        )

    if not complete:
        lines.extend(
            [
                "Shadow run incomplete: story and label differences are suppressed.",
                "",
            ]
        )
        return "\n".join(lines)

    lines.extend(
        [
            f"Overlap: **{len(shared)}** shared stories, **+{len(added)}** added by `{shadow_label}`, **-{len(removed)}** removed compared to `{prod_label}`.",
            "",
        ]
    )

    lines.append(f"## Stories added by shadow `{shadow_label}` ({len(added)})")
    if added:
        for rank, row in added:
            link = markdown_link(row["title"], row["url"])
            source = markdown_escape(row.get("source", ""))
            suffix = f" ({source})" if source else ""
            lines.append(f"- #{rank} {link}{suffix}")
    else:
        lines.append("- None")
    lines.append("")

    lines.append(f"## Stories removed compared to prod `{prod_label}` ({len(removed)})")
    if removed:
        for rank, row in removed:
            link = markdown_link(row["title"], row["url"])
            source = markdown_escape(_source_for_prod_row(row, snapshot))
            suffix = f" ({source})" if source else ""
            lines.append(f"- #{rank} {link}{suffix}")
    else:
        lines.append("- None")
    lines.append("")

    ans_prod = _production_answers_by_key(prod_status, snapshot or {})
    ans_shadow = _shadow_answers_by_key(shadow_res)
    diffs = []
    for key in ans_prod:
        if key not in ans_shadow:
            continue
        left, right = ans_prod[key], ans_shadow[key]
        if left["answers"] != right["answers"] or left["admit"] != right["admit"]:
            diffs.append((left, right))

    lines.append(f"## Per-article label or admission differences ({len(diffs)})")
    if diffs:
        for left, right in diffs:
            raw_title = (
                (right["title"] or "").strip()
                or (left["title"] or "").strip()
                or right["url"]
            )
            title = markdown_escape(raw_title)
            lines.append(f"- **{title}**")
            lines.append(
                f"  - prod `{prod_label}`: admit=`{_safe_code(left['admit'])}` "
                f"(`{_safe_code(left['reason'])}`) · {_format_answers(left['answers'])}"
            )
            lines.append(
                f"  - shadow `{shadow_label}`: admit=`{_safe_code(right['admit'])}` "
                f"(`{_safe_code(right['reason'])}`) · {_format_answers(right['answers'])}"
            )
    else:
        lines.append(
            "- Identical answers and admission decisions across all candidates."
        )
    lines.append("")
    return "\n".join(lines)


def build_sanitized_summary(evaluation, snapshot=None):
    """Build sanitized JSON summary with no article text or credentials."""
    if evaluation["status"] == "skipped":
        return {
            "captured_at": evaluation.get("captured_at"),
            "status": "skipped",
            "reason": evaluation["reason"],
            "production_selection": evaluation.get("production_selection"),
            "production_model": evaluation.get("production_model"),
            "production_model_id": evaluation.get("production_model_id"),
            "shadow_model": evaluation["shadow_model"],
            "shadow_model_id": evaluation["shadow_model_id"],
        }

    prod_status = evaluation["production_status"]
    shadow_res = evaluation["shadow_result"]
    complete = shadow_res["status"] == "complete"

    prod_urls = [row["url"] for row in prod_status.get("selected_articles") or []]
    prod_keys = {_canonical_key(u): u for u in prod_urls}

    if complete:
        shadow_urls = [row["url"] for row in shadow_res.get("candidate_selected") or []]
        shadow_keys = {_canonical_key(u): u for u in shadow_urls}
        overlap_count = len(set(prod_keys) & set(shadow_keys))
        added_urls = [u for k, u in shadow_keys.items() if k not in prod_keys]
        removed_urls = [u for k, u in prod_keys.items() if k not in shadow_keys]
        ans_prod = _production_answers_by_key(prod_status, snapshot or {})
        ans_shadow = _shadow_answers_by_key(shadow_res)
        diff_count = sum(
            1
            for key in ans_prod
            if key in ans_shadow
            and (
                ans_prod[key]["answers"] != ans_shadow[key]["answers"]
                or ans_prod[key]["admit"] != ans_shadow[key]["admit"]
            )
        )
        shadow_selected_count = len(shadow_urls)
    else:
        shadow_urls = []
        shadow_selected_count = None
        overlap_count = None
        added_urls = []
        removed_urls = []
        diff_count = None

    return {
        "captured_at": evaluation["captured_at"],
        "policy_version": comparison.POLICY_VERSION,
        "status": shadow_res["status"],
        "production": {
            "model": evaluation["production_model"],
            "model_id": evaluation["production_model_id"],
            "runtime_seconds": prod_status.get("runtime_seconds"),
            "usage": prod_status.get("usage"),
            "selected_count": len(prod_urls),
            "selected_urls": prod_urls,
        },
        "shadow": {
            "model": evaluation["shadow_model"],
            "model_id": evaluation["shadow_model_id"],
            "status": shadow_res["status"],
            "failure": shadow_res.get("failure"),
            "runtime_seconds": shadow_res["runtime_seconds"],
            "usage": shadow_res["usage"],
            "selected_count": shadow_selected_count,
            "selected_urls": shadow_urls,
        },
        "overlap_count": overlap_count,
        "added_urls": added_urls,
        "removed_urls": removed_urls,
        "label_or_admission_diff_count": diff_count,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Shadow-evaluate one challenger Clef model against production status.json."
    )
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--production-status", type=Path, required=True)
    parser.add_argument("--shadow-model", choices=tuple(MODELS), required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--link-outcomes", type=Path)
    parser.add_argument("--fetch-missing-links", action="store_true")
    parser.add_argument("--request-limit", type=int, default=100)
    parser.add_argument("--input-byte-limit", type=int, default=1_000_000)
    parser.add_argument("--link-request-limit", type=int, default=100)
    args = parser.parse_args(argv)

    if min(args.request_limit, args.input_byte_limit, args.link_request_limit) < 1:
        parser.error("Request and byte limits must be positive")
    if args.output_dir.exists() or args.output_dir.is_symlink():
        parser.error("--output-dir must be a new directory")

    try:
        snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
        prod_status = json.loads(args.production_status.read_text(encoding="utf-8"))
        frozen_links = None
        if args.link_outcomes is not None:
            frozen_links = json.loads(args.link_outcomes.read_text(encoding="utf-8"))
        evaluation = run_shadow_eval(
            snapshot,
            prod_status,
            shadow_model=args.shadow_model,
            provider=comparison.LazyCloudflare(
                args.request_limit,
                args.input_byte_limit,
                model=MODELS[args.shadow_model],
            ),
            fetch_missing_links=args.fetch_missing_links,
            frozen_links=frozen_links,
            link_request_limit=args.link_request_limit,
        )
        diff_md = render_shadow_diff(evaluation, snapshot=snapshot)
        summary = build_sanitized_summary(evaluation, snapshot=snapshot)
    except (ValueError, TypeError, KeyError, OSError, AssessmentError) as exc:
        parser.error(f"Cannot run shadow evaluation ({type(exc).__name__})")

    args.output_dir.mkdir(parents=True)
    (args.output_dir / "diff.md").write_text(diff_md, encoding="utf-8")
    (args.output_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return 0 if evaluation["status"] in {"complete", "skipped"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
