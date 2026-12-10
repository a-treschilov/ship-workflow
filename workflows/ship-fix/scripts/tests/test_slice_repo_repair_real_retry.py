"""Retry a failed integration-author operation without duplicating its work."""

import unittest
from test_slice_repo_repair_real_dispatch import SliceRepoRealDispatchTests


class SliceRepoRealRetryTests(SliceRepoRealDispatchTests):
    pass


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoRealRetryTests("test_coordinator_retries_a_failed_unsubmitted_author_response")])
