"""Offline tests for side-by-side Cloudflare Clef model comparison."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import compare_clef_models as clef_diff
from scripts.model_assessment import AssessmentAnswers
from tests.test_compare_model_reports import Provider, row, snapshot


class CompareClefModelsTests(unittest.TestCase):
    def test_side_by_side_comparison_reports_added_removed_and_label_diffs(self):
        value = snapshot(
            [
                row(0, title="AI [system] <v1>"),
                row(1, title="Borderline story", admit=False),
                row(2, title="Another story"),
            ]
        )
        provider_a = Provider(
            {
                "Borderline story": AssessmentAnswers(
                    "no", "no", "opinion or discussion"
                ),
            },
            model="@cf/cloudflare/clef",
        )
        provider_b = Provider(
            {
                "Another story": AssessmentAnswers("no", "no", "mainly promotion"),
            },
            model="@cf/cloudflare/clef-2",
        )
        paired = clef_diff.compare_two_models(
            value,
            model_a="clef",
            model_b="clef-2",
            provider_a=provider_a,
            provider_b=provider_b,
        )
        markdown = clef_diff.render_model_comparison(paired)

        self.assertIn("`clef` vs `clef-2`", markdown)
        self.assertIn("@cf/cloudflare/clef-2", markdown)
        self.assertIn("Stories added by `clef-2` (1)", markdown)
        self.assertIn("Borderline story", markdown)
        self.assertIn("Stories removed compared to `clef` (1)", markdown)
        self.assertIn("Another story", markdown)
        self.assertIn("Per-article label or admission differences (2)", markdown)
        # External title characters are escaped safely.
        self.assertNotIn("<v1>", markdown)

    def test_cli_writes_sanitized_outputs_and_rejects_identical_models(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            snap_path = root / "capture.json"
            snap_path.write_text(
                json.dumps(snapshot([row(0), row(1, admit=False)])), encoding="utf-8"
            )
            out_dir = root / "out"
            providers = [
                Provider(model="@cf/cloudflare/clef"),
                Provider(model="@cf/cloudflare/clef-2"),
            ]
            with patch.object(
                clef_diff.comparison, "LazyCloudflare", side_effect=providers
            ) as factory:
                code = clef_diff.main(
                    [
                        str(snap_path),
                        "--model-a",
                        "clef",
                        "--model-b",
                        "clef-2",
                        "--output-dir",
                        str(out_dir),
                    ]
                )
            self.assertEqual(code, 0)
            self.assertEqual(factory.call_count, 2)
            self.assertEqual(
                factory.call_args_list[0].kwargs["model"], "@cf/cloudflare/clef"
            )
            self.assertEqual(
                factory.call_args_list[1].kwargs["model"], "@cf/cloudflare/clef-2"
            )
            self.assertTrue((out_dir / "diff.md").exists())
            self.assertTrue((out_dir / "clef.md").exists())
            self.assertTrue((out_dir / "clef-2.md").exists())
            summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["arm_a"]["model_id"], "@cf/cloudflare/clef")
            self.assertEqual(summary["arm_b"]["model_id"], "@cf/cloudflare/clef-2")
            self.assertNotIn("Synthetic AI measurements", json.dumps(summary))

            with self.assertRaises(SystemExit):
                clef_diff.main(
                    [
                        str(snap_path),
                        "--model-a",
                        "clef-2",
                        "--model-b",
                        "clef-2",
                        "--output-dir",
                        str(root / "out2"),
                    ]
                )


if __name__ == "__main__":
    unittest.main()
