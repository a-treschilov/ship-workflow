"""Scope and technical retries must retain separate budgets across Git recovery."""

import unittest
from test_slice_repo_git_unregistered_real import SliceRepoGitUnregisteredRealTests
from test_slice_recovery import workflow


class SliceRepoGitMixedScopeRetryRealTests(SliceRepoGitUnregisteredRealTests):
    def test_scope_then_technical_failure_keeps_both_attempts(self):
        self.exercise_repo_recovery(automatic=True, retry_once="scope-then-technical")
        self.assertEqual("recognized\n", (self.repo / "a-new.txt").read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoGitMixedScopeRetryRealTests(
        "test_scope_then_technical_failure_keeps_both_attempts")])
