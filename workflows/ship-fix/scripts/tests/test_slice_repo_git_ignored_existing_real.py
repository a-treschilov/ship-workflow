"""An ignored Git user file keeps its initial contents through reconciliation."""

import unittest
from test_slice_repo_git_existing_unregistered_real import SliceRepoGitExistingUnregisteredRealTests


class SliceRepoGitIgnoredExistingRealTests(SliceRepoGitExistingUnregisteredRealTests):
    def setUp(self):
        super().setUp()
        self.ignore_new = True

    def test_existing_ignored_git_file_preserves_initial_user_content(self):
        self.test_existing_git_file_preserves_initial_user_content()


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoGitIgnoredExistingRealTests(
        "test_existing_ignored_git_file_preserves_initial_user_content")])
