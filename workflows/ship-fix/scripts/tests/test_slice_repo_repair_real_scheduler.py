"""Run the sliced repository recovery through the scheduler."""

import unittest
from test_slice_repo_repair_real_dispatch import SliceRepoRealDispatchTests


class SliceRepoRealSchedulerTests(SliceRepoRealDispatchTests):
    pass


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoRealSchedulerTests("test_coordinator_repairs_and_rechecks_the_whole_repository")])
