"""A newly created ignored file needs the same sealed Git recovery proof."""

import unittest
from test_slice_repo_git_unregistered_real import SliceRepoGitUnregisteredRealTests


class SliceRepoGitIgnoredUnregisteredRealTests(SliceRepoGitUnregisteredRealTests):
    def setUp(self):
        super().setUp()
        self.ignore_new = True

    def test_interrupted_git_author_reconciles_ignored_new_file(self):
        self.test_interrupted_git_author_reconciles_new_file()


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoGitIgnoredUnregisteredRealTests(
        "test_interrupted_git_author_reconciles_ignored_new_file")])
