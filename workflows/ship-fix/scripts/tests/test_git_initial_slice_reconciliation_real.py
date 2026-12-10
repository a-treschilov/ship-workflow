"""An initial Git slice should reconcile its recognized unregistered edit."""

import subprocess
import unittest
from test_autonomous_slicer import AutonomousSlicerTests


class GitInitialSliceReconciliationTests(AutonomousSlicerTests):
    def setUp(self):
        super().setUp()
        def git(*args):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        git("init", "-q")
        git("add", "--", "source.txt")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")

    def test_completed_git_slice_reconciles_unregistered_edit(self):
        self.exercise_detached_bootstrap_slices(reconcile="completed")

    def test_existing_git_slice_file_preserves_user_baseline(self):
        (self.repo / "a.txt").write_text("existing user work\n")
        self.exercise_detached_bootstrap_slices(reconcile="existing")

    def test_deleted_git_slice_file_preserves_user_baseline(self):
        (self.repo / "a.txt").write_text("existing user work\n")
        self.exercise_detached_bootstrap_slices(reconcile="deleted")

    def test_unfamiliar_git_slice_file_is_preserved(self):
        self.exercise_detached_bootstrap_slices(reconcile="unfamiliar")

    def test_git_slice_accounts_technical_and_scope_retries_separately(self):
        self.exercise_detached_bootstrap_slices(reconcile="mixed")


def load_tests(loader, tests, pattern):
    names = ("test_completed_git_slice_reconciles_unregistered_edit", "test_existing_git_slice_file_preserves_user_baseline",
             "test_deleted_git_slice_file_preserves_user_baseline", "test_unfamiliar_git_slice_file_is_preserved",
             "test_git_slice_accounts_technical_and_scope_retries_separately")
    return unittest.TestSuite(GitInitialSliceReconciliationTests(name) for name in names)
