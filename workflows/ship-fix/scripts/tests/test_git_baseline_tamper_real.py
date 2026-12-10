"""A corrupted initial Git baseline must stop an author before source writes."""

from pathlib import Path
import unittest
from test_autonomous_slice_implementation import auto
from test_slice_repo_git_policy_real import SliceRepoGitPolicyRealTests
from test_slice_recovery import workflow


class GitBaselineTamperRealTests(SliceRepoGitPolicyRealTests):
    def test_tampered_baseline_prevents_author_write(self):
        args, _ = self.prepare_run()
        original = (self.repo / "a.txt").read_bytes()
        initial = workflow.history(self.run / "api")[0][2]
        baseline = Path(initial["baseline_dir"]) / "a.txt"
        baseline.write_text("tampered baseline\n")
        try:
            result = self.run_step(auto, args)
        except ValueError as error:
            self.assertIn("baseline", str(error).lower())
        else:
            self.assertEqual("blocked", result["status"], result)
        self.assertEqual(original, (self.repo / "a.txt").read_bytes())


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([GitBaselineTamperRealTests("test_tampered_baseline_prevents_author_write")])
