"""Ignored test output must not stop an otherwise valid Git run."""

import subprocess
import json
from pathlib import Path
import unittest
from test_git_initial_author_reconciliation_real import GitInitialAuthorReconciliationTests
from lifecycle_context import workflow


class GitInitialAuthorGeneratedOutputTests(GitInitialAuthorReconciliationTests):
    def setUp(self):
        super().setUp()
        (self.repo / ".gitignore").write_text("generated.log\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "--", ".gitignore"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Fixture", "-c",
                        "user.email=fixture@example.invalid", "commit", "-qm", "ignore fixture"],
                       check=True, capture_output=True)
        self.automatic_check_code = "from pathlib import Path; Path('generated.log').write_text('test output\\n')"

    def test_ignored_gate_output_does_not_block_the_run(self):
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal()
        self.assert_protected_baseline()

    def test_ignored_gate_output_is_not_attributed_to_the_author_retry(self):
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal(reconcile=True)
        self.assert_protected_baseline()

    def test_unregistered_protected_edit_does_not_destroy_original_content(self):
        self.overwrite_protected = True
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal()
        run = self.project / "plans/.fix-runs/from-automatic-input"
        starts = [json.loads(path.read_text()) for path in (run / "telemetry").glob("auto-implement-*-start.json")
                  if "-retry-" not in path.name]
        records = [item["author_git_source"] for item in starts if item.get("author_git_source", {}).get("protection")]
        self.assertTrue(records)
        saved = json.loads(Path(records[0]["protection"]["path"]).read_text())
        self.assertEqual("test output\n", (Path(saved["baseline_dir"]) / "generated.log").read_text())
        self.assertEqual("1", (self.root / "protected-author-executions").read_text())

    def assert_protected_baseline(self):
        run = self.project / "plans/.fix-runs/from-automatic-input"
        starts = [json.loads(path.read_text()) for path in (run / "telemetry").glob("auto-implement-*-start.json")]
        records = [item["author_git_source"] for item in starts if item.get("author_git_source", {}).get("protection")]
        self.assertTrue(records)
        reference = records[0]["protection"]
        saved = json.loads(Path(reference["path"]).read_text())
        backup = Path(saved["baseline_dir"]) / "generated.log"
        self.assertEqual("test output\n", backup.read_text())
        (self.project / "shared-input.txt").write_text("original dependency\n")
        backup.write_text("tampered\n")
        with self.assertRaises(ValueError):
            workflow.validate_history(str(run / "contract.json"), "api")


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(GitInitialAuthorGeneratedOutputTests(name) for name in
        ("test_ignored_gate_output_does_not_block_the_run", "test_ignored_gate_output_is_not_attributed_to_the_author_retry",
         "test_unregistered_protected_edit_does_not_destroy_original_content"))
