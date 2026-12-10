"""An unstarted repo integration preserves an ignored Git file on retry."""

import subprocess
import unittest

from test_slice_repo_preintent_reproduction import SliceRepoPreintentTests


class GitSliceRepoPreintentTests(SliceRepoPreintentTests):
    def setUp(self):
        super().setUp()
        def git(*args):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        git("init", "-q")
        (self.repo / ".gitignore").write_text("generated.log\n")
        git("add", "--", "a.txt", "b.txt", ".gitignore")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
        (self.repo / "generated.log").write_text("protected user content\n")
        self.initial_repo = self.cap(["a.txt", "b.txt"], "repo-initial-git.json")
        self.bases = {"a": self.cap(["a.txt"], "base-a-git.json"),
                      "b": self.cap(["b.txt"], "base-b-git.json")}

    def test_retry_preserves_ignored_user_content(self):
        self.test_failed_launch_uses_a_new_attempt()
        self.assertEqual("protected user content\n", (self.repo / "generated.log").read_text())


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([GitSliceRepoPreintentTests("test_retry_preserves_ignored_user_content")])
