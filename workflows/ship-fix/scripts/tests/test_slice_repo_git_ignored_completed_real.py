"""A completed repair cannot hide an ignored new file from reconciliation."""

import unittest
from test_slice_repo_git_completed_unregistered_real import SliceRepoGitCompletedUnregisteredRealTests


class SliceRepoGitIgnoredCompletedRealTests(SliceRepoGitCompletedUnregisteredRealTests):
    def prepare_run(self, **kwargs):
        self.ignore_new = True
        return super().prepare_run(**kwargs)

    def test_completed_git_repair_reconciles_ignored_file(self):
        self.exercise_repo_recovery(automatic=True, retry_once="completed-unregistered")
        self.assertEqual("partial new\n", (self.repo / "a-new.txt").read_text())
        self.assertEqual(1, len(list((self.run / "api/slices/a/repo-review-repair").glob("*/evidence/adoptions/*.json"))))


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoGitIgnoredCompletedRealTests(
        "test_completed_git_repair_reconciles_ignored_file")])
