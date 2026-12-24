"""Offline tests for single-challenger Clef shadow evaluation."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import shadow_clef_eval as shadow
from scripts.model_assessment import AssessmentAnswers
from tests.test_compare_model_reports import Provider, row, snapshot


def _production_status(
    value,
    *,
    selection="model-assisted",
    model="@cf/cloudflare/clef",
    selected_indices=(0, 2),
    answer_overrides=None,
):
    overrides = answer_overrides or {}
    collection = value["collection"]
    decisions = []
    for idx in selected_indices:
        item = collection[idx]
        answers = overrides.get(
            item["title"],
            {
                "ai_subject": "yes",
                "engineering_detail": "yes",
                "article_type": "technical explanation",
            },
        )
        decisions.append(
            {
                "id": idx,
                "url": item["url"],
                "baseline_admit": bool(item.get("baseline_admit", True)),
                "candidate_admit": True,
                "reason": "model_ai_subject_yes",
                "applied": True,
                "answers": answers,
            }
        )
    for idx, item in enumerate(collection):
        if idx in selected_indices:
            continue
        answers = overrides.get(
            item["title"],
            {
                "ai_subject": "no",
                "engineering_detail": "no",
                "article_type": "opinion or discussion",
            },
        )
        decisions.append(
            {
                "id": idx,
                "url": item["url"],
                "baseline_admit": bool(item.get("baseline_admit", False)),
                "candidate_admit": False,
                "reason": "model_ai_subject_no",
                "applied": True,
                "answers": answers,
            }
        )
    return {
        "selection": selection,
        "policy": "content-shadow-v1",
        "model": model,
        "failure": None,
        "runtime_seconds": 12.34,
        "usage": {
            "new_assessment_attempts": len(collection),
            "reported_input_tokens": 50000,
            "reported_output_tokens": 0,
            "unknown_input_usage_count": 0,
            "unknown_output_usage_count": 0,
        },
        "selected_articles": [
            {
                "id": idx,
                "title": collection[idx]["title"],
                "url": collection[idx]["url"],
            }
            for idx in selected_indices
        ],
        "decisions": decisions,
    }


class ShadowClefEvalTests(unittest.TestCase):
    def test_shadow_eval_reuses_prod_status_and_reports_diffs(self):
        value = snapshot(
            [
                row(0, title="AI [system] <v1>"),
                row(1, title="Borderline story", admit=False),
                row(2, title="Another story"),
            ]
        )
        prod_status = _production_status(
            value,
            model="@cf/cloudflare/clef",
            selected_indices=(0, 2),
        )
        shadow_provider = Provider(
            {
                "Another story": AssessmentAnswers("no", "no", "mainly promotion"),
            },
            model="@cf/cloudflare/clef-2",
        )
        evaluation = shadow.run_shadow_eval(
            value,
            prod_status,
            shadow_model="clef-2",
            provider=shadow_provider,
        )
        self.assertEqual(evaluation["status"], "complete")
        markdown = shadow.render_shadow_diff(evaluation, snapshot=value)
        self.assertIn("prod `clef` vs shadow `clef-2`", markdown)
        self.assertIn("Stories added by shadow `clef-2` (1)", markdown)
        self.assertIn("Borderline story", markdown)
        self.assertIn("Stories removed compared to prod `clef` (1)", markdown)
        self.assertIn("Another story", markdown)
        self.assertIn("Per-article label or admission differences (2)", markdown)
        self.assertNotIn("<v1>", markdown)

        summary = shadow.build_sanitized_summary(evaluation, snapshot=value)
        self.assertEqual(summary["overlap_count"], 1)
        self.assertEqual(len(summary["added_urls"]), 1)
        self.assertEqual(len(summary["removed_urls"]), 1)
        self.assertEqual(summary["label_or_admission_diff_count"], 2)
        self.assertNotIn("Synthetic AI measurements", json.dumps(summary))

    def test_shadow_eval_skips_when_same_model_or_rules_fallback(self):
        value = snapshot([row(0)])
        same = _production_status(
            value, model="@cf/cloudflare/clef-2", selected_indices=(0,)
        )
        res_same = shadow.run_shadow_eval(value, same, shadow_model="clef-2")
        self.assertEqual(res_same["status"], "skipped")
        self.assertEqual(res_same["reason"], "same_model_as_production")

        fallback = _production_status(
            value, selection="rules-fallback", selected_indices=(0,)
        )
        res_fb = shadow.run_shadow_eval(value, fallback, shadow_model="clef-2")
        self.assertEqual(res_fb["status"], "skipped")
        self.assertEqual(res_fb["reason"], "production_not_model_assisted")

    def test_cli_invokes_only_one_provider_and_writes_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            value = snapshot([row(0), row(1, admit=False)])
            snap_path = root / "capture.json"
            snap_path.write_text(json.dumps(value), encoding="utf-8")
            status_path = root / "status.json"
            status_path.write_text(
                json.dumps(
                    _production_status(
                        value, model="@cf/cloudflare/clef", selected_indices=(0,)
                    )
                ),
                encoding="utf-8",
            )
            out_dir = root / "shadow-out"
            provider = Provider(model="@cf/cloudflare/clef-2")
            with patch.object(
                shadow.comparison, "LazyCloudflare", return_value=provider
            ) as factory:
                code = shadow.main(
                    [
                        "--snapshot",
                        str(snap_path),
                        "--production-status",
                        str(status_path),
                        "--shadow-model",
                        "clef-2",
                        "--output-dir",
                        str(out_dir),
                    ]
                )
            self.assertEqual(code, 0)
            self.assertEqual(factory.call_count, 1)
            self.assertEqual(factory.call_args.kwargs["model"], "@cf/cloudflare/clef-2")
            self.assertTrue((out_dir / "diff.md").exists())
            self.assertTrue((out_dir / "summary.json").exists())


if __name__ == "__main__":
    unittest.main()
