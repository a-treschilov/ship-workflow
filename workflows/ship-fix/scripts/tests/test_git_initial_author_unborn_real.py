"""An unborn Git repository can reconcile its initial author's partial work."""

import subprocess
import unittest
from autonomous_schedule_fixtures import AutonomousScheduleFixture


class GitInitialAuthorUnbornTests(AutonomousScheduleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)

    def test_unborn_git_author_reconciles_unregistered_edit(self):
        self.exercise_auto_completes_verified_fix_after_revising_invalid_proposal(reconcile=True)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([GitInitialAuthorUnbornTests("test_unborn_git_author_reconciles_unregistered_edit")])
