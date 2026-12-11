"""A recovered new file survives later work by a second slice author."""

import unittest
from test_slice_repo_repair_real_dispatch import SliceRepoRealDispatchTests


class SliceRepoMultiUnregisteredRealTests(SliceRepoRealDispatchTests):
    def prepare_run(self, **kwargs):
        return super().prepare_run(**{**kwargs, "expanded_slice_scope": True, "complete_inventory": True})

    def test_multiple_authors_recheck_reconciled_new_file(self):
        self.exercise_repo_recovery(automatic=True, retry_once="unregistered", multiple=True)
        self.assertEqual("partial new\n", (self.repo / "a-new.txt").read_text())


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoMultiUnregisteredRealTests(
        "test_multiple_authors_recheck_reconciled_new_file")])
