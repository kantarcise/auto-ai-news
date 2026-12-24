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
    failure=None,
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
        "failure": failure,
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
    def test_shadow_eval_reuses_prod_status_escapes_and_sanitizes(self):
        value = snapshot(
            [
                row(0, title="Shared AI story"),
                row(1, title="Borderline [system] <v1>", admit=False),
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
        self.assertIn(r"Borderline \[system\] &lt;v1&gt;", markdown)
        self.assertNotIn("<v1>", markdown)
        self.assertIn("Stories removed compared to prod `clef` (1)", markdown)
        self.assertIn("Another story", markdown)
        self.assertIn("Per-article label or admission differences (2)", markdown)
        self.assertNotIn("Synthetic AI measurements", markdown)

        summary = shadow.build_sanitized_summary(evaluation, snapshot=value)
        self.assertEqual(summary["overlap_count"], 1)
        self.assertEqual(len(summary["added_urls"]), 1)
        self.assertEqual(len(summary["removed_urls"]), 1)
        self.assertEqual(summary["label_or_admission_diff_count"], 2)
        self.assertNotIn("Synthetic AI measurements", json.dumps(summary))

    def test_incomplete_shadow_run_suppresses_comparison_metrics(self):
        value = snapshot([row(0), row(1, admit=False), row(2)])
        prod_status = _production_status(
            value, model="@cf/cloudflare/clef", selected_indices=(0, 2)
        )
        failing_provider = Provider(fail_after=1, model="@cf/cloudflare/clef-2")
        evaluation = shadow.run_shadow_eval(
            value,
            prod_status,
            shadow_model="clef-2",
            provider=failing_provider,
        )
        self.assertEqual(evaluation["status"], "unavailable")
        markdown = shadow.render_shadow_diff(evaluation, snapshot=value)
        self.assertIn("Shadow Failure", markdown)
        self.assertIn("Shadow run incomplete", markdown)
        self.assertNotIn("Stories added by shadow", markdown)

        summary = shadow.build_sanitized_summary(evaluation, snapshot=value)
        self.assertEqual(summary["status"], "unavailable")
        self.assertIsNone(summary["shadow"]["selected_count"])
        self.assertEqual(summary["shadow"]["selected_urls"], [])
        self.assertIsNone(summary["overlap_count"])
        self.assertEqual(summary["added_urls"], [])
        self.assertEqual(summary["removed_urls"], [])
        self.assertIsNone(summary["label_or_admission_diff_count"])

    def test_duplicate_urls_are_keyed_by_candidate_id(self):
        shared_url = "https://example.com/shared"
        first = row(0, title="First copy", admit=True)
        second = row(1, title="Second copy", admit=False)
        first["url"] = shared_url
        first["comparison_candidate"]["canonical_url"] = shared_url
        second["url"] = shared_url
        second["comparison_candidate"]["canonical_url"] = shared_url
        value = snapshot([first, second])
        prod_status = _production_status(
            value, model="@cf/cloudflare/clef", selected_indices=(0,)
        )
        shadow_provider = Provider(
            {
                "First copy": AssessmentAnswers("no", "no", "opinion or discussion"),
                "Second copy": AssessmentAnswers("yes", "yes", "technical explanation"),
            },
            model="@cf/cloudflare/clef-2",
        )
        evaluation = shadow.run_shadow_eval(
            value, prod_status, shadow_model="clef-2", provider=shadow_provider
        )
        summary = shadow.build_sanitized_summary(evaluation, snapshot=value)
        self.assertEqual(summary["label_or_admission_diff_count"], 2)

    def test_shadow_eval_skips_when_same_model_or_rules_fallback(self):
        value = snapshot([row(0)])
        same = _production_status(
            value, model="@cf/cloudflare/clef-2", selected_indices=(0,)
        )
        res_same = shadow.run_shadow_eval(value, same, shadow_model="clef-2")
        self.assertEqual(res_same["status"], "skipped")
        self.assertEqual(res_same["reason"], "same_model_as_production")
        md_same = shadow.render_shadow_diff(res_same, snapshot=value)
        self.assertIn("Production selection:** `model-assisted`", md_same)
        self.assertIn("Production model:** `clef-2`", md_same)
        sum_same = shadow.build_sanitized_summary(res_same, snapshot=value)
        self.assertEqual(sum_same["production_selection"], "model-assisted")
        self.assertEqual(sum_same["production_model"], "clef-2")

        fallback = _production_status(
            value, selection="rules-fallback", selected_indices=(0,)
        )
        res_fb = shadow.run_shadow_eval(value, fallback, shadow_model="clef-2")
        self.assertEqual(res_fb["status"], "skipped")
        self.assertEqual(res_fb["reason"], "production_not_model_assisted")

    def test_validation_rejects_malformed_missing_id_or_mismatched_inputs(self):
        value = snapshot([row(0)])
        with self.assertRaises(TypeError):
            shadow.run_shadow_eval(value, ["not-a-dict"], shadow_model="clef-2")

        missing_id = _production_status(
            value, model="@cf/cloudflare/clef", selected_indices=(0,)
        )
        del missing_id["decisions"][0]["id"]
        with self.assertRaises(ValueError):
            shadow.run_shadow_eval(value, missing_id, shadow_model="clef-2")

        dup_id = _production_status(
            snapshot([row(0), row(1)]),
            model="@cf/cloudflare/clef",
            selected_indices=(0, 1),
        )
        dup_id["decisions"][1]["id"] = dup_id["decisions"][0]["id"]
        dup_id["decisions"][1]["url"] = dup_id["decisions"][0]["url"]
        with self.assertRaises(ValueError):
            shadow.run_shadow_eval(
                snapshot([row(0), row(1)]), dup_id, shadow_model="clef-2"
            )

        mismatched = _production_status(
            value, model="@cf/cloudflare/clef", selected_indices=(0,)
        )
        mismatched["decisions"][0]["url"] = "https://example.com/different"
        with self.assertRaises(ValueError):
            shadow.run_shadow_eval(value, mismatched, shadow_model="clef-2")

    def test_frozen_link_outcomes_prevent_duplicate_supplemental_fetches(self):
        value = snapshot([row(0), row(1, admit=False), row(2, admit=False)])
        # Remove URLs 1 and 2 from the baseline capture link_outcomes so both
        # are supplemental URLs requiring live checks if not frozen.
        value["link_outcomes"].pop("https://example.com/1", None)
        value["link_outcomes"].pop("https://example.com/2", None)
        prod_status = _production_status(
            value, model="@cf/cloudflare/clef", selected_indices=(0, 1)
        )
        checked = []

        def fake_check(url):
            checked.append(url)
            return True, ""

        # Production checked URL 1 already; shadow admits both 1 and 2.
        frozen_links = {
            **value["link_outcomes"],
            "https://example.com/1": {"accessible": True, "reason": ""},
        }
        shadow_provider = Provider(model="@cf/cloudflare/clef-2")
        with patch.object(
            shadow.comparison.report, "check_url_accessible", side_effect=fake_check
        ):
            evaluation = shadow.run_shadow_eval(
                value,
                prod_status,
                shadow_model="clef-2",
                provider=shadow_provider,
                fetch_missing_links=True,
                frozen_links=frozen_links,
            )
        self.assertEqual(evaluation["status"], "complete")
        # Shared supplemental URL 1 is reused; only challenger-only URL 2 is checked.
        self.assertEqual(checked, ["https://example.com/2"])

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            snap_path = root / "capture.json"
            snap_path.write_text(json.dumps(value), encoding="utf-8")
            bad_status = root / "bad.json"
            bad_status.write_text("[]", encoding="utf-8")
            out_dir = root / "out"
            with self.assertRaises(SystemExit) as ctx:
                shadow.main(
                    [
                        "--snapshot",
                        str(snap_path),
                        "--production-status",
                        str(bad_status),
                        "--shadow-model",
                        "clef-2",
                        "--output-dir",
                        str(out_dir),
                    ]
                )
            self.assertEqual(ctx.exception.code, 2)
            self.assertFalse(out_dir.exists())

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

            # Failing shadow provider returns exit code 1.
            fail_out = root / "shadow-fail"
            failing = Provider(fail_after=1, model="@cf/cloudflare/clef-2")
            with patch.object(
                shadow.comparison, "LazyCloudflare", return_value=failing
            ):
                fail_code = shadow.main(
                    [
                        "--snapshot",
                        str(snap_path),
                        "--production-status",
                        str(status_path),
                        "--shadow-model",
                        "clef-2",
                        "--output-dir",
                        str(fail_out),
                    ]
                )
            self.assertEqual(fail_code, 1)


if __name__ == "__main__":
    unittest.main()
