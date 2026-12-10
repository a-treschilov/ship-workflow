"""Non-Git scope and technical retries must preserve their own budgets."""

import unittest
from test_slice_repo_unregistered_real import SliceRepoUnregisteredRealTests
from test_slice_recovery import workflow


class SliceRepoMixedScopeRetryRealTests(SliceRepoUnregisteredRealTests):
    def test_scope_then_technical_failure_keeps_both_attempts(self):
        self.exercise_repo_recovery(automatic=True, retry_once="scope-then-technical")
        self.assertEqual("recognized\n", (self.repo / "a-new.txt").read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoMixedScopeRetryRealTests(
        "test_scope_then_technical_failure_keeps_both_attempts")])
