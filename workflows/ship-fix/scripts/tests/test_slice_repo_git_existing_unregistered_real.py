"""A pre-existing Git user file keeps its original baseline after reconciliation."""

import hashlib
import json
from pathlib import Path
import unittest
from test_slice_repo_git_unregistered_real import SliceRepoGitUnregisteredRealTests
from test_slice_recovery import workflow


class SliceRepoGitExistingUnregisteredRealTests(SliceRepoGitUnregisteredRealTests):
    def prepare_run(self, **kwargs):
        (self.repo / "a-new.txt").write_text("original user content\n")
        return super().prepare_run(**kwargs)

    def test_existing_git_file_preserves_initial_user_content(self):
        self.exercise_repo_recovery(automatic=True, retry_once="unregistered")
        self.assertEqual("partial new\n", (self.repo / "a-new.txt").read_text())
        records = list((self.run / "api/slices/a/repo-review-repair").glob("*/evidence/adoptions/*.json"))
        self.assertEqual(1, len(records))
        adopted = json.loads(records[0].read_text())
        self.assertEqual("git-scope-v1", adopted["kind"])
        self.assertEqual(hashlib.sha256(b"original user content\n").hexdigest(), adopted["baseline"]["state"]["sha256"])
        initial = workflow.history(self.run / "api")[0][2]
        baseline = Path(initial["baseline_dir"]) / "a-new.txt"
        self.assertEqual("original user content\n", baseline.read_text())
        baseline.write_text("tampered\n")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoGitExistingUnregisteredRealTests(
        "test_existing_git_file_preserves_initial_user_content")])
