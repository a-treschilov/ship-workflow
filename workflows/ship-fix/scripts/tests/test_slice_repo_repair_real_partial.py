"""Resume and audit registered partial integration work."""

import unittest
from test_slice_repo_repair_real_dispatch import SliceRepoRealDispatchTests


class SliceRepoRealPartialTests(SliceRepoRealDispatchTests):
    pass


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoRealPartialTests("test_coordinator_recovers_registered_partial_author_work")])
