"""A tracked but dirty Git file retains the user's pre-run contents."""

import subprocess
import unittest
from test_slice_repo_git_existing_unregistered_real import SliceRepoGitExistingUnregisteredRealTests
from test_slice_repo_repair_real_dispatch import SliceRepoRealDispatchTests


class SliceRepoGitDirtyExistingRealTests(SliceRepoGitExistingUnregisteredRealTests):
    def prepare_run(self, **kwargs):
        def git(*args):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        (self.repo / "a-new.txt").write_text("committed content\n")
        git("init", "-q")
        git("add", "--", "source.txt", "a.txt", "b.txt", "a-new.txt")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
        (self.repo / "a-new.txt").write_text("original user content\n")
        return SliceRepoRealDispatchTests.prepare_run(self, **{**kwargs, "expanded_slice_scope": True,
                                                                "complete_inventory": True})

    def test_dirty_git_user_file_preserves_initial_contents(self):
        self.test_existing_git_file_preserves_initial_user_content()


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoGitDirtyExistingRealTests("test_dirty_git_user_file_preserves_initial_contents")])
