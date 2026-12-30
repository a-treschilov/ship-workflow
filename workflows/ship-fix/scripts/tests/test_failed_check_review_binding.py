"""A dependent review repair stays bound to its failed-check reservation."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from lifecycle_context import workflow as real_workflow


PATH = Path(__file__).resolve().parents[2] / "lib" / "slice_author_binding.py"
SPEC = importlib.util.spec_from_file_location("failed_check_review_binding_test", PATH)
binding = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(binding)


class FailedCheckReviewBindingTests(unittest.TestCase):
    def setUp(self):
        self.contract = Path("/run/contract.json")
        self.ready = Path("/run/repo/state-5.json")
        self.reference = {"path": "/run/auth.json", "sha256": "auth-sha"}
        self.reserved = {"path": "/run/repo/state-3.json", "sha256": "reservation-sha", "reference": self.reference,
                         "authorization": {"execution_order": ["b"]}}
        self.checkpoint = {"slice_id": "b", "authorization_path": self.reference["path"],
                           "authorization_sha256": self.reference["sha256"], "reservation_path": self.reserved["path"],
                           "reservation_sha256": self.reserved["sha256"], "author_agent_id": "original-author"}
        self.records = {"/run/checkpoint.json": self.checkpoint,
                        "/run/auth.json": {"kind": "autonomous-slice-failed-check-v2"}}
        self.event = {"integration_path": "/run/checkpoint.json", "artifact_hashes": {"/run/checkpoint.json": "checkpoint-sha"},
                      "author_agent_id": "original-author"}
        self.rows = [(5, self.ready, {"slice_failed_check_reservation": self.reference})]
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        self.workflow = SimpleNamespace(require=require, guard_path=lambda *_: None, read_policy=lambda _: (),
            helper_contract_binding=lambda path, policy, expected: (policy, expected),
            guarded_sha=lambda *_: "checkpoint-sha", guarded_load=lambda path, _: self.records[str(path)],
            verify_failed_check_checkpoint=Mock(return_value=self.checkpoint),
            pending_slice_failed_check=Mock(return_value=self.reserved),
            verify_failed_check_reservation_historical=Mock(return_value=self.reserved), history=lambda *_: self.rows)

    def resolve(self, recorded=None):
        return binding.integration_context(self.contract, {}, "repo", "b", self.event, self.ready,
                                           workflow=self.workflow, recorded=recorded)

    def test_current_and_historical_observation_share_the_same_binding(self):
        result = self.resolve()
        self.assertEqual({"path": self.reserved["path"], "sha256": self.reserved["sha256"]}, result["reservation"])
        self.assertEqual(result, self.resolve(recorded=result))
        self.workflow.verify_failed_check_reservation_historical.assert_called_once()

    def test_changed_author_reservation_or_completed_repair_is_rejected(self):
        self.event["author_agent_id"] = "other"
        with self.assertRaisesRegex(ValueError, "reserved failed check"):
            self.resolve()
        self.event["author_agent_id"] = "original-author"
        self.checkpoint["reservation_sha256"] = "other"
        with self.assertRaisesRegex(ValueError, "reserved failed check"):
            self.resolve()
        self.checkpoint["reservation_sha256"] = self.reserved["sha256"]
        self.rows[0][2]["slice_failed_check_recovery_path"] = "/run/completed"
        with self.assertRaisesRegex(ValueError, "no longer current"):
            self.resolve()

    def test_read_exclusions_refuse_before_checkpoint_verifier(self):
        self.workflow.helper_contract_binding = real_workflow.helper_contract_binding
        self.workflow.with_read_policy = real_workflow.with_read_policy
        with real_workflow.state.controller_binding.read_scope(str(self.contract), (("/private", ("file",)),)):
            with self.assertRaisesRegex(ValueError, "unrestricted read policy"):
                self.resolve()
        self.workflow.verify_failed_check_checkpoint.assert_not_called()


if __name__ == "__main__":
    unittest.main()
