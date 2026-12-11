"""A Git edit between attempts must stay untouched and unclaimed."""

import unittest
from unittest.mock import patch
from test_slice_repo_git_policy_real import SliceRepoGitPolicyRealTests
from test_slice_repo_repair_real_dispatch import schedule


class SliceRepoGitExternalEditRealTests(SliceRepoGitPolicyRealTests):
    def prepare_run(self, **kwargs):
        return super().prepare_run(**{**kwargs, "expanded_slice_scope": True})

    def test_external_git_change_between_attempts_remains_untouched(self):
        original = schedule._step
        changed = False
        def intervene(*args, **kwargs):
            nonlocal changed
            result = original(*args, **kwargs)
            if not changed and list((self.run / "api/slices/a/repo-review-repair").glob("*/partial-checkpoint.json")):
                (self.repo / "a-new.txt").write_text("external user change\n")
                changed = True
            return result
        with patch.object(schedule, "_step", side_effect=intervene):
            with self.assertRaises((ValueError, AssertionError)) as caught:
                self.exercise_repo_recovery(automatic=True, retry_once="unregistered")
        self.assertTrue(changed)
        self.assertTrue(any(message in str(caught.exception) for message in (
            "Reconciled source changed between integration attempts",
            "Integration retry source changed after its recorded boundary")), str(caught.exception))
        self.assertEqual("external user change\n", (self.repo / "a-new.txt").read_text())


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoGitExternalEditRealTests(
        "test_external_git_change_between_attempts_remains_untouched")])
