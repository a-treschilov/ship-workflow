"""An interrupted integration author can reconcile a new uniquely owned file."""

import json
from pathlib import Path
import unittest
from test_slice_repo_repair_real_dispatch import SliceRepoRealDispatchTests
from test_slice_recovery import workflow


class SliceRepoUnregisteredRealTests(SliceRepoRealDispatchTests):
    def prepare_run(self, **kwargs):
        return super().prepare_run(**{**kwargs, "expanded_slice_scope": True, "complete_inventory": True})

    def test_partial_unregistered_file_is_reconciled_by_original_author(self):
        self.exercise_repo_recovery(automatic=True, retry_once="unregistered")
        self.assertEqual("partial new\n", (self.repo / "a-new.txt").read_text())
        records = list((self.run / "api/slices/a/repo-review-repair").glob("*/evidence/adoptions/*.json"))
        self.assertEqual(1, len(records))
        self.assertEqual({"kind": "missing"}, json.loads(records[0].read_text())["baseline"]["state"])
        reports = list((self.run / "api/slices/a/repo-review-repair").glob("*/reconciliation.json"))
        self.assertEqual(1, len(reports))
        original = reports[0].read_bytes()
        reports[0].write_text("{}")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        reports[0].write_bytes(original)
        recovered = next(row[2] for row in workflow.history(self.run / "api")
                         if row[2].get("slice_repair_recovery_path"))
        scope_path = Path(recovered["scope_path"])
        original_scope = scope_path.read_bytes()
        scope_path.write_text("[]")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        scope_path.write_bytes(original_scope)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoUnregisteredRealTests(
        "test_partial_unregistered_file_is_reconciled_by_original_author")])
