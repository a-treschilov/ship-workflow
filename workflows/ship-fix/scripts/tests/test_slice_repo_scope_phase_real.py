"""Exercise the complete-inventory integration author boundary."""

import unittest
from test_slice_repo_repair_real_dispatch import SliceRepoRealDispatchTests


class SliceRepoScopePhaseRealTests(SliceRepoRealDispatchTests):
    def prepare_run(self, **kwargs):
        return super().prepare_run(**{**kwargs, "expanded_slice_scope": True, "complete_inventory": True})

    def test_integration_author_records_full_baseline(self):
        self.exercise_repo_recovery(automatic=True)
        starts = list((self.run / "telemetry").glob("auto-slice-repo-repair-*-start.json"))
        self.assertEqual(1, len(starts))
        start = workflow.guarded_load(starts[0], workflow.contract(self.contract))
        baseline = start["slice_integration_inventory"]
        self.assertEqual(start["phase_id"], baseline["phase_id"])
        self.assertEqual(start["integration_checkpoint_sha256"], baseline["checkpoint_sha256"])
        self.assertIn("a.txt", baseline["source"]["files"])


from test_slice_recovery import workflow


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoScopePhaseRealTests("test_integration_author_records_full_baseline")])
