"""Compare two Cloudflare Clef models side by side on one frozen evidence snapshot."""

import argparse
import json
from pathlib import Path

from scripts import compare_model_reports as comparison
from scripts.cloudflare_assessment import MODELS
from scripts.generate_report import markdown_escape, markdown_link
from scripts.model_assessment import AssessmentError


def compare_two_models(
    snapshot,
    *,
    model_a="clef",
    model_b="clef-2",
    provider_a=None,
    provider_b=None,
    fetch_missing_links=False,
    link_request_limit=100,
    production=True,
):
    """Run two Clef models on the exact same frozen snapshot and link outcomes."""
    if model_a not in MODELS or model_b not in MODELS:
        raise ValueError("Unsupported model selector")
    full_a, full_b = MODELS[model_a], MODELS[model_b]
    result_a = comparison.compare(
        snapshot,
        mode="shadow",
        provider=provider_a,
        fetch_missing_links=fetch_missing_links,
        link_request_limit=link_request_limit,
        production=production,
        model=full_a,
    )
    # Reuse frozen link outcomes from arm A while allowing arm B to check
    # newly admitted URLs within the shared link request budget.
    remaining_links = max(0, link_request_limit - result_a["new_link_requests"])
    result_b = comparison.compare(
        snapshot,
        mode="shadow",
        provider=provider_b,
        fetch_missing_links=fetch_missing_links and remaining_links > 0,
        frozen_links=result_a["link_outcomes"],
        link_request_limit=max(1, remaining_links),
        production=production,
        model=full_b,
    )
    return {
        "model_a": model_a,
        "model_a_id": full_a,
        "model_b": model_b,
        "model_b_id": full_b,
        "captured_at": snapshot["captured_at"],
        "result_a": result_a,
        "result_b": result_b,
    }


def _answers_by_url(result):
    answers = {}
    for decision in result["decisions"]:
        record = result["assessments"].get(decision.get("assessment_key"), {})
        answers[decision["url"]] = {
            "title": decision.get("title", ""),
            "admit": decision["candidate_admit"],
            "reason": decision["reason"],
            "answers": record.get("answers") or {},
        }
    return answers


def render_model_comparison(paired):
    """Render a sanitized Markdown diff comparing model A vs model B."""
    label_a, label_b = paired["model_a"], paired["model_b"]
    res_a, res_b = paired["result_a"], paired["result_b"]
    usage_a, usage_b = res_a["usage"], res_b["usage"]

    sel_a = {
        row["url"]: (i + 1, row) for i, row in enumerate(res_a["candidate_selected"])
    }
    sel_b = {
        row["url"]: (i + 1, row) for i, row in enumerate(res_b["candidate_selected"])
    }
    added = [sel_b[url] for url in sel_b if url not in sel_a]
    removed = [sel_a[url] for url in sel_a if url not in sel_b]
    shared = [url for url in sel_b if url in sel_a]

    both_complete = res_a["status"] == "complete" and res_b["status"] == "complete"

    lines = [
        f"# Side-by-side Clef comparison: `{label_a}` vs `{label_b}`",
        "",
        f"- **Snapshot captured at:** `{paired['captured_at']}`",
        f"- **Policy:** `{comparison.POLICY_VERSION}` (unpublished comparison; no release modified)",
        "",
        "| Metric | "
        + f"`{label_a}` (`{paired['model_a_id']}`)"
        + " | "
        + f"`{label_b}` (`{paired['model_b_id']}`)"
        + " |",
        "| :--- | ---: | ---: |",
        f"| Status | `{res_a['status']}` | `{res_b['status']}` |",
        f"| Selected stories | {len(sel_a) if res_a['status'] == 'complete' else 'n/a'} | {len(sel_b) if res_b['status'] == 'complete' else 'n/a'} |",
        f"| Runtime (s) | {res_a['runtime_seconds']:.2f} | {res_b['runtime_seconds']:.2f} |",
        f"| Assessment calls | {usage_a['new_assessment_attempts']} | {usage_b['new_assessment_attempts']} |",
        f"| Reported input tokens | {usage_a['reported_input_tokens']} | {usage_b['reported_input_tokens']} |",
        "",
    ]

    if res_a["failure"] or res_b["failure"]:
        lines.append("## Failures")
        if res_a["failure"]:
            lines.append(f"- `{label_a}`: `{res_a['failure'].get('code', 'unknown')}`")
        if res_b["failure"]:
            lines.append(f"- `{label_b}`: `{res_b['failure'].get('code', 'unknown')}`")
        lines.append("")

    if not both_complete:
        lines.append(
            "Comparison incomplete: story and label differences are suppressed because one or both arms did not complete."
        )
        lines.append("")
        return "\n".join(lines)

    lines.extend(
        [
            f"Overlap: **{len(shared)}** shared stories, **+{len(added)}** added by `{label_b}`, **-{len(removed)}** removed compared to `{label_a}`.",
            "",
        ]
    )

    lines.append(f"## Stories added by `{label_b}` ({len(added)})")
    if added:
        for rank, row in added:
            link = markdown_link(row["title"], row["url"])
            source = markdown_escape(row.get("source", ""))
            lines.append(f"- #{rank} {link} ({source})")
    else:
        lines.append("- None")
    lines.append("")

    lines.append(f"## Stories removed compared to `{label_a}` ({len(removed)})")
    if removed:
        for rank, row in removed:
            link = markdown_link(row["title"], row["url"])
            source = markdown_escape(row.get("source", ""))
            lines.append(f"- #{rank} {link} ({source})")
    else:
        lines.append("- None")
    lines.append("")

    ans_a = _answers_by_url(res_a)
    ans_b = _answers_by_url(res_b)
    diffs = []
    for url in ans_a:
        if url not in ans_b:
            continue
        left, right = ans_a[url], ans_b[url]
        if left["answers"] != right["answers"] or left["admit"] != right["admit"]:
            diffs.append((url, left, right))

    lines.append(f"## Per-article label or admission differences ({len(diffs)})")
    if diffs:
        for url, left, right in diffs:
            title = markdown_escape(left["title"] or right["title"] or url)
            lines.append(f"- **{title}**")
            lines.append(
                f"  - `{label_a}`: admit=`{left['admit']}` (`{left['reason']}`) · "
                f"ai={left['answers'].get('ai_subject')}, "
                f"eng={left['answers'].get('engineering_detail')}, "
                f"type={left['answers'].get('article_type')}"
            )
            lines.append(
                f"  - `{label_b}`: admit=`{right['admit']}` (`{right['reason']}`) · "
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


def _sanitized_arm_summary(label, model_id, result):
    return {
        "model": label,
        "model_id": model_id,
        "status": result["status"],
        "failure": result["failure"],
        "runtime_seconds": result["runtime_seconds"],
        "usage": result["usage"],
        "selected_count": len(result["candidate_selected"]),
        "selected_urls": [row["url"] for row in result["candidate_selected"]],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Compare two Cloudflare Clef models on one frozen snapshot."
    )
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--model-a", choices=tuple(MODELS), default="clef")
    parser.add_argument("--model-b", choices=tuple(MODELS), default="clef-2")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--fetch-missing-links", action="store_true")
    parser.add_argument("--request-limit", type=int, default=100)
    parser.add_argument("--input-byte-limit", type=int, default=1_000_000)
    parser.add_argument("--link-request-limit", type=int, default=100)
    args = parser.parse_args(argv)

    if args.model_a == args.model_b:
        parser.error("--model-a and --model-b must differ")
    if min(args.request_limit, args.input_byte_limit, args.link_request_limit) < 1:
        parser.error("Request and byte limits must be positive")
    if args.output_dir.exists():
        parser.error("--output-dir must be a new directory")

    try:
        snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
        paired = compare_two_models(
            snapshot,
            model_a=args.model_a,
            model_b=args.model_b,
            provider_a=comparison.LazyCloudflare(
                args.request_limit, args.input_byte_limit, model=MODELS[args.model_a]
            ),
            provider_b=comparison.LazyCloudflare(
                args.request_limit, args.input_byte_limit, model=MODELS[args.model_b]
            ),
            fetch_missing_links=args.fetch_missing_links,
            link_request_limit=args.link_request_limit,
        )
    except (ValueError, TypeError, KeyError, OSError, AssessmentError) as exc:
        parser.error(f"Cannot compare models: {exc}")

    args.output_dir.mkdir(parents=True)
    diff_md = render_model_comparison(paired)
    (args.output_dir / "diff.md").write_text(diff_md, encoding="utf-8")
    (args.output_dir / f"{args.model_a}.md").write_text(
        paired["result_a"]["candidate_report"], encoding="utf-8"
    )
    (args.output_dir / f"{args.model_b}.md").write_text(
        paired["result_b"]["candidate_report"], encoding="utf-8"
    )
    summary = {
        "captured_at": paired["captured_at"],
        "policy_version": comparison.POLICY_VERSION,
        "arm_a": _sanitized_arm_summary(
            args.model_a, paired["model_a_id"], paired["result_a"]
        ),
        "arm_b": _sanitized_arm_summary(
            args.model_b, paired["model_b_id"], paired["result_b"]
        ),
    }
    (args.output_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    both_complete = (
        paired["result_a"]["status"] == "complete"
        and paired["result_b"]["status"] == "complete"
    )
    return 0 if both_complete else 1


if __name__ == "__main__":
    raise SystemExit(main())
