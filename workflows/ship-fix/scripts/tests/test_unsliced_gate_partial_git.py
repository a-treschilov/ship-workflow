"""Git gate retries preserve both partial repairs and pre-existing ignored work."""

import subprocess
import unittest

from test_git_worktree_review_repair_real import GitWorktreeReviewRepairTests
from test_unsliced_gate_partial_reproduction import UnslicedGatePartialTests


class GitUnslicedGatePartialTests(UnslicedGatePartialTests):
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

    def test_partial_retry_keeps_protected_work_and_audits_history(self):
        self.test_partial_gate_author_is_retried()
        self.assertEqual("protected user content\n", (self.repo / "generated.log").read_text())


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([GitUnslicedGatePartialTests("test_partial_retry_keeps_protected_work_and_audits_history")])
