"""Verify repo findings again after multiple original slice authors edit."""

import unittest
from test_slice_repo_repair_real_dispatch import SliceRepoRealDispatchTests


class SliceRepoRealMultiownerTests(SliceRepoRealDispatchTests):
    pass


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoRealMultiownerTests("test_coordinator_refreshes_evidence_after_multiple_slice_authors")])
