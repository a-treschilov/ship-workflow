"""A recovered Git file remains covered when a second author continues."""

import unittest
from test_slice_repo_git_policy_real import SliceRepoGitPolicyRealTests


class SliceRepoGitMultiUnregisteredRealTests(SliceRepoGitPolicyRealTests):
    def prepare_run(self, **kwargs):
        return super().prepare_run(**{**kwargs, "expanded_slice_scope": True})

    def test_multiple_git_authors_recheck_reconciled_file(self):
        self.exercise_repo_recovery(automatic=True, retry_once="unregistered", multiple=True)
        self.assertEqual("partial new\n", (self.repo / "a-new.txt").read_text())


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoGitMultiUnregisteredRealTests(
        "test_multiple_git_authors_recheck_reconciled_file")])
