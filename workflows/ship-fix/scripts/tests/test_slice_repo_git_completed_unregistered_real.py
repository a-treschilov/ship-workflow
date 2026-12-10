"""A completed repair with an unregistered edit needs a scope retry."""

import unittest
from test_slice_repo_git_unregistered_real import SliceRepoGitUnregisteredRealTests


class SliceRepoGitCompletedUnregisteredRealTests(SliceRepoGitUnregisteredRealTests):
    def test_completed_git_repair_reconciles_unregistered_edit(self):
        self.exercise_repo_recovery(automatic=True, retry_once="completed-unregistered")
        self.assertEqual("partial new\n", (self.repo / "a-new.txt").read_text())
        self.assertEqual(1, len(list((self.run / "api/slices/a/repo-review-repair").glob("*/evidence/adoptions/*.json"))))


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoGitCompletedUnregisteredRealTests(
        "test_completed_git_repair_reconciles_unregistered_edit")])
