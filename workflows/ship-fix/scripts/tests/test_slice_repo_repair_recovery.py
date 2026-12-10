"""A repo recovery cannot be assembled from unperformed slice repairs."""

import importlib.util
from pathlib import Path
import unittest

from test_slice_recovery import SliceRecoveryTests, workflow
from test_slice_repo_repair_authorization import authorization


path = Path(__file__).resolve().parents[2] / "lib/slice_repo_repair_recovery.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_repo_repair_recovery", path)
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)


class SliceRepoRepairRecoveryTests(SliceRecoveryTests):
    def test_refuses_to_certify_slices_before_their_recheck(self):
        self.start_repo_recovery(finding_names=("a",), autonomous=True)
        granted = authorization.publish(self.contract, "api", workflow=workflow,
                                        journal=workflow._load_internal("operation_journal"))
        final = workflow.manifest(self.c, "api", self.repo_capture())
        with self.assertRaisesRegex(ValueError, "has not completed its integration recheck"):
            recovery.prepare(self.contract, "api", granted["path"], granted["sha256"], final, workflow=workflow)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoRepairRecoveryTests("test_refuses_to_certify_slices_before_their_recheck")])
