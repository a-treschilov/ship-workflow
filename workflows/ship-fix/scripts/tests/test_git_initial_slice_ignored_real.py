"""An ignored file created by the initial slice author must be reconciled."""

import subprocess
import unittest
from test_git_initial_slice_reconciliation_real import GitInitialSliceReconciliationTests


class GitInitialSliceIgnoredTests(GitInitialSliceReconciliationTests):
    def setUp(self):
        super().setUp()
        (self.repo / ".gitignore").write_text("a.txt\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "--", ".gitignore"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Fixture", "-c",
                        "user.email=fixture@example.invalid", "commit", "-qm", "ignore fixture"],
                       check=True, capture_output=True)

    def test_completed_git_slice_reconciles_ignored_file(self):
        self.exercise_detached_bootstrap_slices(reconcile="completed")

    def test_existing_ignored_user_file_keeps_its_baseline(self):
        (self.repo / "a.txt").write_text("existing user work\n")
        self.exercise_detached_bootstrap_slices(reconcile="existing")


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(GitInitialSliceIgnoredTests(name) for name in
        ("test_completed_git_slice_reconciles_ignored_file", "test_existing_ignored_user_file_keeps_its_baseline"))
