"""A sliced reviewer recovers pre-intent failure without losing its history."""

import hashlib
import json
import time
import unittest
from unittest.mock import patch

from test_autonomous_slice_review import AutonomousSliceReviewTests, auto, workflow


class SliceReviewPreintentRetryTests(AutonomousSliceReviewTests):
    def test_slice_reviewer_retry_is_sealed(self):
        args, touched = self.prepare_slice(retries=1)
        with patch.object(auto.phase.agent_operation, "start", return_value=None):
            first = auto.advance(*args)
        self.assertEqual("running", first["status"], first)
        identifier = first["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        diagnostic = operations / (identifier + "-worker-stderr")
        diagnostic.write_text("slice review worker failed before intent")
        deadline, result = time.monotonic() + 120, first
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = auto.advance(*args)
            time.sleep(.02)
        self.assertEqual("reviewed", result["status"], result)
        self.assertTrue(result["phase_id"].endswith("-retry-1"), result)
        self.assertEqual("accepted", self.move_slice("a", "accepted", touched)["status"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])
        with self.assertRaisesRegex(ValueError, "already been retired"):
            auto.journal.start_worker(operations, identifier, task["argv"], self.project, task["prompt"],
                                      locks=task["locks"], policy_contract=self.contract)
        diagnostic.write_text("tampered")
        with self.assertRaises(ValueError):
            workflow.audit_slice_history(self.contract, "api", "a", strict=True)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceReviewPreintentRetryTests("test_slice_reviewer_retry_is_sealed")])
