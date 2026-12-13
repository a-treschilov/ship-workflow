"""An ignored user file remains recoverable during a Git author's first attempt."""

import subprocess
import unittest
from test_git_initial_author_reconciliation_real import GitInitialAuthorReconciliationTests


class GitInitialAuthorIgnoredTests(GitInitialAuthorReconciliationTests):
    def setUp(self):
        super().setUp()
        (self.repo / ".gitignore").write_text("new-file.txt\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "--", ".gitignore"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Fixture", "-c",
                        "user.email=fixture@example.invalid", "commit", "-qm", "ignore fixture"],
                       check=True, capture_output=True)

    def test_existing_ignored_user_file_keeps_original_baseline(self):
        self.test_existing_unregistered_git_file_keeps_original_baseline()

    def test_initial_author_can_directly_adopt_its_ignored_edit(self):
        (self.repo / "new-file.txt").write_text("original user work\n")
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal(adopt=True)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(GitInitialAuthorIgnoredTests(name) for name in
        ("test_existing_ignored_user_file_keeps_original_baseline", "test_initial_author_can_directly_adopt_its_ignored_edit"))
