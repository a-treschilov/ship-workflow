"""Review-repair retirement retains Git worktree and protected user files."""

import subprocess
import unittest

from lifecycle_context import workflow
from test_git_worktree_review_repair_real import GitWorktreeReviewRepairTests
from test_repair_preintent_reproduction import RepairPreintentTests
from test_autonomous_repair import repair


class GitRepairPreintentTests(RepairPreintentTests):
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

    def test_git_retry_preserves_ignored_user_content(self):
        self.failed_launch()
        result = self.finish_step(repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual("protected user content\n", (self.repo / "generated.log").read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([GitRepairPreintentTests("test_git_retry_preserves_ignored_user_content")])
