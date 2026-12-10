"""A second technical failure retains an author's already recognized file."""

import unittest
from test_slice_repo_repair_real_dispatch import SliceRepoRealDispatchTests


class SliceRepoUnregisteredTwiceRealTests(SliceRepoRealDispatchTests):
    def prepare_run(self, **kwargs):
        return super().prepare_run(**{**kwargs, "expanded_slice_scope": True,
                                     "complete_inventory": True, "technical_retries": 2})

    def test_recognized_file_survives_another_failed_attempt(self):
        self.exercise_repo_recovery(automatic=True, retry_once="unregistered-twice")
        self.assertEqual("recognized\n", (self.repo / "a-new.txt").read_text())


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoUnregisteredTwiceRealTests(
        "test_recognized_file_survives_another_failed_attempt")])
