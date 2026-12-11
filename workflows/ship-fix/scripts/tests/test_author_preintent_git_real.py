"""An unstarted author retry preserves Git worktree protection and history."""

import subprocess
import unittest

from test_author_preintent_reproduction import AuthorPreintentReproductionTests
from test_git_worktree_review_repair_real import GitWorktreeReviewRepairTests
from lifecycle_context import workflow


class GitAuthorPreintentTests(AuthorPreintentReproductionTests):
    ready = GitWorktreeReviewRepairTests.ready

    def setUp(self):
        super().setUp()
        def git(*args):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        git("init", "-q")
        (self.repo / ".gitignore").write_text("generated.log\n")
        git("add", "--", "source.txt", ".gitignore")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
        self.protected_repair_safe = True

    def test_retired_author_preserves_ignored_user_content_and_audits(self):
        identifier, _ = self.prepare_failed_launch()
        result = self.finish()
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("protected user content\n", (self.repo / "generated.log").read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        marker = self.run / "operations" / (identifier + "-author-retired.json")
        self.assertTrue(marker.exists())

    def test_user_git_change_after_failed_launch_prevents_retirement(self):
        identifier, _ = self.prepare_failed_launch()
        protected = self.repo / "generated.log"
        protected.write_text("new user content\n")
        result = self.finish()
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("new user content\n", protected.read_text())
        self.assertFalse((self.run / "operations" / (identifier + "-author-retired.json")).exists())


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(GitAuthorPreintentTests(name) for name in (
        "test_retired_author_preserves_ignored_user_content_and_audits",
        "test_user_git_change_after_failed_launch_prevents_retirement"))
