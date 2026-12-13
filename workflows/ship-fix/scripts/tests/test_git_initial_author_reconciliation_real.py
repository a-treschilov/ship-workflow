"""Git's initial author should recover an unregistered edit without user intervention."""

import subprocess
from pathlib import Path
import unittest
from autonomous_schedule_fixtures import AutonomousScheduleFixture
from lifecycle_context import workflow


class GitInitialAuthorReconciliationTests(AutonomousScheduleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        def git(*args):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        git("init", "-q")
        git("add", "--", "source.txt")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")

    def test_completed_git_author_reconciles_unregistered_edit(self):
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal(reconcile=True)

    def test_existing_unregistered_git_file_keeps_original_baseline(self):
        (self.repo / "new-file.txt").write_text("original user work\n")
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal(reconcile=True)
        contract = self.project / "plans/.fix-runs/from-automatic-input/contract.json"
        initial = workflow.history(contract.parent / "api")[0][2]
        self.assertEqual("original user work\n", (Path(initial["baseline_dir"]) / "new-file.txt").read_text())

    def test_deleted_git_file_keeps_original_baseline(self):
        (self.repo / "new-file.txt").write_text("original user work\n")
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal(reconcile="deleted")
        contract = self.project / "plans/.fix-runs/from-automatic-input/contract.json"
        initial = workflow.history(contract.parent / "api")[0][2]
        self.assertEqual("original user work\n", (Path(initial["baseline_dir"]) / "new-file.txt").read_text())

    def test_registered_partial_git_author_edit_survives_technical_retry(self):
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal(reconcile="technical")

    def test_git_author_accounts_technical_and_scope_retries_separately(self):
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal(reconcile="mixed")

    def test_interrupted_git_author_keeps_registered_partial_work(self):
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal(reconcile="interrupted")


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(GitInitialAuthorReconciliationTests(name) for name in
        ("test_completed_git_author_reconciles_unregistered_edit", "test_existing_unregistered_git_file_keeps_original_baseline",
         "test_deleted_git_file_keeps_original_baseline", "test_registered_partial_git_author_edit_survives_technical_retry",
         "test_git_author_accounts_technical_and_scope_retries_separately",
         "test_interrupted_git_author_keeps_registered_partial_work"))
