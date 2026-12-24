"""Run one challenger Clef model in shadow mode against production status.json.

Reuses the frozen snapshot and production decisions from the same daily run so
the baseline model is never billed twice and published releases stay untouched.
"""

import argparse
import json
from pathlib import Path

from scripts import compare_model_reports as comparison
from scripts.cloudflare_assessment import MODELS
from scripts.generate_report import markdown_escape, markdown_link
from scripts.model_assessment import AssessmentError

MODEL_ID_TO_SELECTOR = {model_id: selector for selector, model_id in MODELS.items()}


def _selector_for_model_id(model_id):
    return MODEL_ID_TO_SELECTOR.get(model_id, model_id or "unknown")


def run_shadow_eval(
    snapshot,
    production_status,
    *,
    shadow_model="clef-2",
    provider=None,
    fetch_missing_links=False,
    link_request_limit=100,
    production=True,
):
    """Evaluate a challenger model against production decisions without modifying output."""
    if shadow_model not in MODELS:
        raise ValueError(f"Unsupported shadow model selector: {shadow_model}")
    if production_status.get("selection") != "model-assisted":
        return {
            "status": "skipped",
            "reason": "production_not_model_assisted",
            "production_selection": production_status.get("selection"),
            "shadow_model": shadow_model,
            "shadow_model_id": MODELS[shadow_model],
        }
    prod_model_id = production_status.get("model", "")
    shadow_model_id = MODELS[shadow_model]
    if prod_model_id == shadow_model_id:
        return {
            "status": "skipped",
            "reason": "same_model_as_production",
            "production_model": _selector_for_model_id(prod_model_id),
            "production_model_id": prod_model_id,
            "shadow_model": shadow_model,
            "shadow_model_id": shadow_model_id,
        }

    result = comparison.compare(
        snapshot,
        mode="shadow",
        provider=provider,
        fetch_missing_links=fetch_missing_links,
        link_request_limit=link_request_limit,
        production=production,
        model=shadow_model_id,
    )
    return {
        "status": result["status"],
        "reason": None,
        "captured_at": snapshot["captured_at"],
        "production_model": _selector_for_model_id(prod_model_id),
        "production_model_id": prod_model_id,
        "production_status": production_status,
        "shadow_model": shadow_model,
        "shadow_model_id": shadow_model_id,
        "shadow_result": result,
    }


def _production_answers_by_url(production_status, snapshot):
    collection = snapshot.get("collection") or []
    answers = {}
    for decision in production_status.get("decisions") or []:
        url = decision.get("url")
        if not url:
            continue
        idx = decision.get("id")
        title = ""
        if isinstance(idx, int) and 0 <= idx < len(collection):
            title = collection[idx].get("title", "")
        answers[url] = {
            "title": title,
            "admit": decision.get("candidate_admit"),
            "reason": decision.get("reason", ""),
            "answers": decision.get("answers") or {},
        }
    return answers


def _shadow_answers_by_url(shadow_result):
    answers = {}
    assessments = shadow_result.get("assessments") or {}
    for decision in shadow_result.get("decisions") or []:
        record = assessments.get(decision.get("assessment_key"), {})
        answers[decision["url"]] = {
            "title": decision.get("title", ""),
            "admit": decision.get("candidate_admit"),
            "reason": decision.get("reason", ""),
            "answers": record.get("answers") or {},
        }
    return answers


def render_shadow_diff(evaluation, snapshot=None):
    """Render a sanitized Markdown diff comparing production vs shadow model."""
    prod_label = evaluation.get("production_model", "prod")
    shadow_label = evaluation["shadow_model"]

    if evaluation["status"] == "skipped":
        return "\n".join(
            [
                f"# Shadow evaluation skipped: `{shadow_label}`",
                "",
                f"- **Reason:** `{evaluation['reason']}`",
                f"- **Production selection:** `{evaluation.get('production_selection') or prod_label}`",
                "",
            ]
        )

    prod_status = evaluation["production_status"]
    shadow_res = evaluation["shadow_result"]
    prod_usage = prod_status.get("usage") or {}
    shadow_usage = shadow_res.get("usage") or {}

    prod_sel = {
        row["url"]: (i + 1, row)
        for i, row in enumerate(prod_status.get("selected_articles") or [])
    }
    shadow_sel = {
        row["url"]: (i + 1, row)
        for i, row in enumerate(shadow_res.get("candidate_selected") or [])
    }
    added = [shadow_sel[url] for url in shadow_sel if url not in prod_sel]
    removed = [prod_sel[url] for url in prod_sel if url not in shadow_sel]
    shared = [url for url in shadow_sel if url in prod_sel]

    prod_runtime = prod_status.get("runtime_seconds")
    prod_runtime_str = (
        f"{prod_runtime:.2f}" if isinstance(prod_runtime, (int, float)) else "n/a"
    )

    lines = [
        f"# Shadow evaluation: prod `{prod_label}` vs shadow `{shadow_label}`",
        "",
        f"- **Snapshot captured at:** `{evaluation['captured_at']}`",
        f"- **Policy:** `{comparison.POLICY_VERSION}` (shadow only; production release untouched; baseline model not re-run)",
        "",
        "| Metric | "
        + f"prod `{prod_label}` (`{evaluation['production_model_id']}`)"
        + " | "
        + f"shadow `{shadow_label}` (`{evaluation['shadow_model_id']}`)"
        + " |",
        "| :--- | ---: | ---: |",
        f"| Status | `complete` | `{shadow_res['status']}` |",
        f"| Selected stories | {len(prod_sel)} | {len(shadow_sel) if shadow_res['status'] == 'complete' else 'n/a'} |",
        f"| Runtime (s) | {prod_runtime_str} | {shadow_res['runtime_seconds']:.2f} |",
        f"| Assessment calls | {prod_usage.get('new_assessment_attempts', 'n/a')} | {shadow_usage.get('new_assessment_attempts', 'n/a')} |",
        f"| Reported input tokens | {prod_usage.get('reported_input_tokens', 'n/a')} | {shadow_usage.get('reported_input_tokens', 'n/a')} |",
        "",
    ]

    if shadow_res.get("failure"):
        lines.extend(
            [
                "## Shadow Failure",
                f"- `{shadow_label}`: `{shadow_res['failure'].get('code', 'unknown')}`",
                "",
            ]
        )

    if shadow_res["status"] != "complete":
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
            lines.append(f"- #{rank} {link} ({source})")
    else:
        lines.append("- None")
    lines.append("")

    lines.append(f"## Stories removed compared to prod `{prod_label}` ({len(removed)})")
    if removed:
        for rank, row in removed:
            link = markdown_link(row["title"], row["url"])
            lines.append(f"- #{rank} {link}")
    else:
        lines.append("- None")
    lines.append("")

    ans_prod = _production_answers_by_url(prod_status, snapshot or {})
    ans_shadow = _shadow_answers_by_url(shadow_res)
    diffs = []
    for url in ans_prod:
        if url not in ans_shadow:
            continue
        left, right = ans_prod[url], ans_shadow[url]
        if left["answers"] != right["answers"] or left["admit"] != right["admit"]:
            diffs.append((url, left, right))

    lines.append(f"## Per-article label or admission differences ({len(diffs)})")
    if diffs:
        for url, left, right in diffs:
            title = markdown_escape(right["title"] or left["title"] or url)
            lines.append(f"- **{title}**")
            lines.append(
                f"  - prod `{prod_label}`: admit=`{left['admit']}` (`{left['reason']}`) · "
                f"ai={left['answers'].get('ai_subject')}, "
                f"eng={left['answers'].get('engineering_detail')}, "
                f"type={left['answers'].get('article_type')}"
            )
            lines.append(
                f"  - shadow `{shadow_label}`: admit=`{right['admit']}` (`{right['reason']}`) · "
                f"ai={right['answers'].get('ai_subject')}, "
                f"eng={right['answers'].get('engineering_detail')}, "
                f"type={right['answers'].get('article_type')}"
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
            "status": "skipped",
            "reason": evaluation["reason"],
            "shadow_model": evaluation["shadow_model"],
            "shadow_model_id": evaluation["shadow_model_id"],
        }

    prod_status = evaluation["production_status"]
    shadow_res = evaluation["shadow_result"]
    prod_urls = [row["url"] for row in prod_status.get("selected_articles") or []]
    shadow_urls = [row["url"] for row in shadow_res.get("candidate_selected") or []]
    prod_set, shadow_set = set(prod_urls), set(shadow_urls)

    ans_prod = _production_answers_by_url(prod_status, snapshot or {})
    ans_shadow = _shadow_answers_by_url(shadow_res)
    diff_count = sum(
        1
        for url in ans_prod
        if url in ans_shadow
        and (
            ans_prod[url]["answers"] != ans_shadow[url]["answers"]
            or ans_prod[url]["admit"] != ans_shadow[url]["admit"]
        )
    )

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
            "selected_count": len(shadow_urls),
            "selected_urls": shadow_urls,
        },
        "overlap_count": len(prod_set & shadow_set),
        "added_urls": [u for u in shadow_urls if u not in prod_set],
        "removed_urls": [u for u in prod_urls if u not in shadow_set],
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
    parser.add_argument("--fetch-missing-links", action="store_true")
    parser.add_argument("--request-limit", type=int, default=100)
    parser.add_argument("--input-byte-limit", type=int, default=1_000_000)
    parser.add_argument("--link-request-limit", type=int, default=100)
    args = parser.parse_args(argv)

    if min(args.request_limit, args.input_byte_limit, args.link_request_limit) < 1:
        parser.error("Request and byte limits must be positive")
    if args.output_dir.exists():
        parser.error("--output-dir must be a new directory")

    try:
        snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
        prod_status = json.loads(args.production_status.read_text(encoding="utf-8"))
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
            link_request_limit=args.link_request_limit,
        )
    except (ValueError, TypeError, KeyError, OSError, AssessmentError) as exc:
        parser.error(f"Cannot run shadow evaluation: {exc}")

    args.output_dir.mkdir(parents=True)
    diff_md = render_shadow_diff(evaluation, snapshot=snapshot)
    (args.output_dir / "diff.md").write_text(diff_md, encoding="utf-8")
    summary = build_sanitized_summary(evaluation, snapshot=snapshot)
    (args.output_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return 0 if evaluation["status"] in {"complete", "skipped"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
