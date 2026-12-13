"""A Git project can keep its run history inside the repository without a gitignore."""

import subprocess
import unittest
from test_git_initial_author_reconciliation_real import GitInitialAuthorReconciliationTests


class GitInitialAuthorProjectRootTests(GitInitialAuthorReconciliationTests):
    def setUp(self):
        super().setUp()
        self.repo = self.project
        self.author_marker_dir = self.root
        self.source = self.repo / "source.txt"
        self.source.write_text("before\n")
        def git(*args):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        git("init", "-q")
        git("add", "--", "source.txt")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")

    def test_completed_git_author_reconciles_with_in_repo_history(self):
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal(reconcile=True)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([GitInitialAuthorProjectRootTests("test_completed_git_author_reconciles_with_in_repo_history")])
