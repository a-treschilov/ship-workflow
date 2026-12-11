"""Complete a verified run after the scheduler repairs a repository review."""

import unittest
from test_slice_repo_repair_real_dispatch import SliceRepoRealDispatchTests


class SliceRepoRealCompletionTests(SliceRepoRealDispatchTests):
    pass


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoRealCompletionTests("test_coordinator_completes_verified_run_after_repo_repair")])
