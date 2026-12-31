"""A reserved phase must use the current failed-check authorization."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from lifecycle_context import workflow as real_workflow


spec = importlib.util.spec_from_file_location(
    "test_reserved_phase_events", Path(__file__).resolve().parents[2] / "lib/phase_events.py")
phase_events = importlib.util.module_from_spec(spec)
spec.loader.exec_module(phase_events)


class ReservedSlicePhaseTests(unittest.TestCase):
    def setUp(self):
        self.recorder = phase_events.PhaseRecorder.__new__(phase_events.PhaseRecorder)
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        self.recorder.state = SimpleNamespace(require=require)
        self.recorder.artifacts = SimpleNamespace(read_policy=Mock(return_value=()), guard_path=Mock())
        self.recorder.access = SimpleNamespace(
            contract=Mock(return_value={}),
            history=Mock(return_value=[(1, Path("/run/repo/slices/a/state.json"),
                                        {"status": "accepted", "integration_path": "/old/checkpoint.json"})]),
            guarded_sha=Mock(return_value="checkpoint-hash"))
        self.reserved = {"authorization": {"execution_order": ["a"], "previous_state_sha256": "state"},
                         "path": "/run/reservation", "sha256": "reservation-hash",
                         "reference": {"path": "/run/authorization", "sha256": "authorization-hash"}}
        self.bound = {"reservation_path": "/run/reservation", "reservation_sha256": "reservation-hash",
                      "authorization_path": "/run/authorization", "authorization_sha256": "authorization-hash",
                      "mode": "repair", "author_agent_id": "original-author"}
        self.verify = Mock(return_value=self.bound)

    def check(self, record):
        workflow = SimpleNamespace()
        verifier = SimpleNamespace(verify_historical=self.verify)
        loader = SimpleNamespace(exec_module=Mock())
        with patch.object(phase_events.importlib.util, "spec_from_file_location", return_value=SimpleNamespace(loader=loader)), \
             patch.object(phase_events.importlib.util, "module_from_spec", side_effect=[workflow, verifier]):
            self.recorder.require_reserved_slice_phase("/run/contract.json", {}, "repo", record, self.reserved)

    def test_dependency_recheck_uses_current_checkpoint_not_previous_integration(self):
        self.check({"repo": "repo", "slice_id": "a", "phase": "pre-review"})
        self.assertEqual("/run/repo/failed-check-checkpoints/state/a.json", self.verify.call_args.args[3])

    def test_writer_requires_original_author_and_current_reservation(self):
        record = {"repo": "repo", "slice_id": "a", "phase": "review-fix", "action": "integration-fix",
                  "agent_id": "original-author", "integration_checkpoint_path": "/current/checkpoint.json",
                  "integration_checkpoint_sha256": "checkpoint-hash"}
        self.check(record)
        with self.assertRaisesRegex(ValueError, "original author"):
            self.check({**record, "agent_id": "other"})
        self.bound["reservation_sha256"] = "other"
        with self.assertRaisesRegex(ValueError, "reserved failed check"):
            self.check(record)
        with self.assertRaisesRegex(ValueError, "checkpoint changed"):
            self.check({**record, "integration_checkpoint_sha256": "other"})

    def test_read_exclusions_refuse_before_checkpoint_access(self):
        self.recorder.artifacts.read_policy.return_value = ("excluded",)
        with self.assertRaisesRegex(ValueError, "read exclusions"):
            self.check({"repo": "repo", "slice_id": "a", "phase": "review"})
        self.recorder.access.history.assert_not_called()
        self.verify.assert_not_called()

    def test_inherited_restrictions_refuse_before_checkpoint_access(self):
        self.recorder.artifacts.read_policy = real_workflow.read_policy
        self.recorder.access.contract = lambda path: real_workflow.with_read_policy({},
            real_workflow.helper_contract_binding(path, (), None)[0])
        with real_workflow.state.controller_binding.read_scope("/run/contract.json", (("/private", ("file",)),)):
            with self.assertRaisesRegex(ValueError, "read exclusions"):
                self.check({"repo": "repo", "slice_id": "a", "phase": "review"})
        self.recorder.access.history.assert_not_called()
        self.verify.assert_not_called()

    def test_dependency_review_finding_returns_to_its_original_author(self):
        self.bound["mode"] = "dependency-recheck"
        self.recorder.access.history.return_value[-1][2]["status"] = "needs-fix"
        record = {"repo": "repo", "slice_id": "a", "phase": "review-fix", "action": "review-fix",
                  "agent_id": "original-author"}
        self.check(record)
        with self.assertRaisesRegex(ValueError, "original author"):
            self.check({**record, "agent_id": "other"})
        with self.assertRaisesRegex(ValueError, "original author"):
            self.check({**record, "action": "integration-fix"})

    def test_unrelated_phases_remain_reserved(self):
        record = {"repo": "repo", "slice_id": "a", "phase": "review"}
        for other in ({**record, "repo": "other"}, {**record, "slice_id": "b"},
                      {**record, "phase": "implement"}):
            with self.subTest(record=other), self.assertRaisesRegex(ValueError, "reserves this repository"):
                self.check(other)
        self.verify.assert_not_called()

    def test_gate_fix_requires_the_reserved_slice_and_original_author(self):
        state = "/run/repo/slices/a/state.json"
        reservation_state = "/run/repo/state-3.json"
        latest = {"status": "accepted", "author_agent_id": "original-author"}
        gate = {"slice_id": "a", "slice_state_path": state, "slice_state_sha256": "checkpoint-hash"}
        self.recorder.access.history.side_effect = lambda path, _: (
            [(1, Path(state), latest)] if str(path).endswith("/slices/a") else
            [(3, Path(reservation_state), {"slice_gate_reservation": gate})])
        self.bound["mode"] = "dependency-recheck"
        record = {"repo": "repo", "slice_id": "a", "phase": "gate-fix", "action": "gate-fix",
                  "agent_id": "original-author", "previous_state_path": state, "previous_state_sha256": "checkpoint-hash",
                  "gate_reservation_state_path": reservation_state, "gate_reservation_state_sha256": "checkpoint-hash"}
        self.check(record)
        for changed in ({"agent_id": "other"}, {"previous_state_sha256": "other"},
                        {"gate_reservation_state_path": "/other"}):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, "reserved author or state"):
                self.check({**record, **changed})


if __name__ == "__main__":
    unittest.main()
