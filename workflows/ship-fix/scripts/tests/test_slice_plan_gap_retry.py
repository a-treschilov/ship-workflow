"""A completed handoff and a technical failure spend separate retry budgets."""

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_retry.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_plan_gap_retry", path)
retry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retry)


class SlicePlanGapRetryTests(unittest.TestCase):
    def test_retry_categories_remain_independent_and_cannot_exceed_limits(self):
        result = retry.budget(["technical", "scope-reconciliation", "technical"], 2, 3)
        self.assertEqual((2, 0, 1, 2), (result["technical_used"], result["technical_remaining"],
                                        result["scope_used"], result["scope_remaining"]))
        with self.assertRaisesRegex(ValueError, "budget exceeded"):
            retry.budget(["scope-reconciliation", "scope-reconciliation"], 3, 1)
        with self.assertRaisesRegex(ValueError, "Invalid"):
            retry.budget(["unknown"], 3, 3)
        with self.assertRaisesRegex(ValueError, "Invalid"):
            retry.budget([{}], 3, 3)

    def test_retry_identity_is_bound_to_checkpoint(self):
        digest = "a" * 64
        self.assertEqual(0, retry.attempt_number(retry.identifier(digest, 0), digest))
        self.assertEqual(2, retry.attempt_number(retry.identifier(digest, 2), digest))
        with self.assertRaises(ValueError):
            retry.identifier(digest, True)
        with self.assertRaises(ValueError):
            retry.attempt_number(retry.identifier(digest, 0) + "-retry-01", digest)

    def test_scope_and_technical_failures_do_not_share_a_category(self):
        agent, common, response = Mock(), Mock(), Mock()
        modules = {"agent_operation": agent, "agent_repair_retry": common, "agent_slice_gate_result": response}
        observation = {"status": "result", "agent": {"status": "completed", "result": "handoff"}}
        response.decode.return_value = {"status": "done", "capsule": "/run/capsule"}
        with patch.object(retry, "load", side_effect=lambda name: modules[name]):
            common.observed_failure.return_value = None
            self.assertEqual("scope-reconciliation", retry.failure_category(observation, "/run/operations", "phase",
                                                                             {"path": "/run/report"}, "/run/evidence"))
            common.observed_failure.return_value = {"failure": "process-failed"}
            self.assertEqual("technical", retry.failure_category(observation, "/run/operations", "phase",
                                                                   {"path": "/run/report"}, "/run/evidence"))
            common.observed_failure.return_value = None
            self.assertIsNone(retry.failure_category(observation, "/run/operations", "phase", None, "/run/evidence"))


if __name__ == "__main__":
    unittest.main()
