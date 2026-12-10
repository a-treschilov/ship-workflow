"""A completed non-Git repair also reconciles an unregistered edit."""

import unittest
from test_slice_repo_unregistered_real import SliceRepoUnregisteredRealTests


class SliceRepoCompletedUnregisteredRealTests(SliceRepoUnregisteredRealTests):
    def test_completed_repair_reconciles_unregistered_edit(self):
        self.exercise_repo_recovery(automatic=True, retry_once="completed-unregistered")
        self.assertEqual("partial new\n", (self.repo / "a-new.txt").read_text())
        self.assertEqual(1, len(list((self.run / "api/slices/a/repo-review-repair").glob("*/evidence/adoptions/*.json"))))


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoCompletedUnregisteredRealTests(
        "test_completed_repair_reconciles_unregistered_edit")])
