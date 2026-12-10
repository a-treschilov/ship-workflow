"""An interrupted Git author should reconcile a genuinely new slice-owned file."""

import json
from pathlib import Path
import unittest
from test_slice_repo_git_policy_real import SliceRepoGitPolicyRealTests
from test_slice_recovery import workflow


class SliceRepoGitUnregisteredRealTests(SliceRepoGitPolicyRealTests):
    def prepare_run(self, **kwargs):
        return super().prepare_run(**{**kwargs, "expanded_slice_scope": True})

    def test_interrupted_git_author_reconciles_new_file(self):
        self.exercise_repo_recovery(automatic=True, retry_once="unregistered")
        self.assertEqual("partial new\n", (self.repo / "a-new.txt").read_text())
        records = list((self.run / "api/slices/a/repo-review-repair").glob("*/evidence/adoptions/*.json"))
        self.assertEqual(1, len(records))
        adopted = json.loads(records[0].read_text())
        self.assertEqual("git-scope-v1", adopted["kind"])
        self.assertEqual({"kind": "missing"}, adopted["baseline"]["state"])
        genesis = Path(adopted["genesis_path"])
        original = genesis.read_bytes()
        genesis.write_text("{}")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        genesis.write_bytes(original)
        reports = list((self.run / "api/slices/a/repo-review-repair").glob("*/reconciliation.json"))
        self.assertEqual(1, len(reports))
        original = reports[0].read_bytes()
        reports[0].write_text("{}")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        reports[0].write_bytes(original)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoGitUnregisteredRealTests(
        "test_interrupted_git_author_reconciles_new_file")])
