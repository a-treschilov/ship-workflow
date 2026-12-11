"""Repair a new slice finding while a repository integration repair is reserved."""

import unittest
from test_slice_repo_repair_real_dispatch import SliceRepoRealDispatchTests


class SliceRepoRealFollowupTests(SliceRepoRealDispatchTests):
    pass


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoRealFollowupTests("test_coordinator_repairs_a_new_slice_review_finding")])
