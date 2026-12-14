"""Failed slice checks must be handed to the bounded original-author repair."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


PATH = Path(__file__).resolve().parents[2] / "lib" / "autonomous_slice_plan_gap.py"
SPEC = importlib.util.spec_from_file_location("plan_gap_gate_dispatch_test", PATH)
controller = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(controller)


class PlanGapGateDispatchTests(unittest.TestCase):
    def run_step(self, checks_result, gate=None, repair_result=None):
        state = Path("/run/repo/slices/a/state-5.json")
        checkpoint = "/run/repo/checkpoint.json"
        event = {"status": "edited-unverified", "integration_path": checkpoint}
        repo_event = {"status": "gates-passed"}
        if gate is not None:
            repo_event["slice_gate_reservation"] = gate
        def history(directory, value):
            return [(1, state, event)] if str(directory).endswith("/slices/a") else [(1, Path("/run/repo/state-6.json"), repo_event)]
        contract = {"slice_schedules": {"repo": {}}, "pre_review_checks": {"repo": [{"kind": "empirical"}]}, "telemetry_policy": {
            "agent_slice_implementation_required": True, "agent_checker_required": True, "agent_plan_gap_required": True}}
        workflow = SimpleNamespace(contract=lambda path: contract, history=history,
            require=lambda condition, message: None if condition else self.fail(message),
            audit_slice_history=Mock(), guarded_sha=lambda path, value: "slice-sha" if path == state else "checkpoint-sha")
        reserved = {"authorization": {"execution_order": ["a"], "starting_slices": {"a": {"state_sha256": "old"}}},
                    "record": {"authorization_path": "/run/auth.json", "authorization_sha256": "auth-sha"}}
        checks = SimpleNamespace(advance=Mock(return_value=checks_result))
        repair = SimpleNamespace(advance=Mock(return_value=repair_result or {"status": "running", "phase_id": "gate-fix"}))
        modules = {"slice_plan_gap_reservation": SimpleNamespace(pending=Mock(return_value=reserved)),
                   "slice_plan_gap_checkpoint": SimpleNamespace(verify_historical=Mock(return_value={
                       "authorization_path": "/run/auth.json", "authorization_sha256": "auth-sha"})),
                   "autonomous_slice_checks": checks, "autonomous_slice_gate_repair": repair}
        with patch.object(controller, "workflow", workflow), patch.object(controller, "load", side_effect=modules.get):
            result = controller.advance("/project", "/run/contract.json", "repo", "codex", "/codex", verify_models=False)
        return result, checks.advance, repair.advance

    def test_failed_check_starts_gate_repair(self):
        result, checks, repair = self.run_step({"status": "blocked", "repairable_failures": [{"id": "test"}]})
        self.assertEqual("running", result["status"])
        checks.assert_called_once()
        repair.assert_called_once()

    def test_existing_reservation_resumes_repair_without_repeating_check(self):
        result, checks, repair = self.run_step({}, {"slice_id": "a", "slice_state_path": "/run/repo/slices/a/state-5.json",
                                                    "slice_state_sha256": "slice-sha"})
        self.assertEqual("running", result["status"])
        checks.assert_not_called()
        repair.assert_called_once()

    def test_nonrepairable_failure_remains_visible(self):
        result, checks, repair = self.run_step({"status": "blocked", "reason": "check infrastructure unavailable"})
        self.assertEqual("check infrastructure unavailable", result["reason"])
        checks.assert_called_once()
        repair.assert_not_called()

    def test_exhausted_gate_budget_does_not_certify_the_slice(self):
        result, checks, repair = self.run_step(
            {"status": "blocked", "repairable_failures": [{"id": "test"}]},
            repair_result={"status": "blocked", "reason": "Gate-fix budget exhausted"})
        self.assertEqual("blocked", result["status"])
        self.assertEqual("Gate-fix budget exhausted", result["reason"])
        checks.assert_called_once()
        repair.assert_called_once()

    def test_dependency_recheck_failure_is_routed_to_original_author(self):
        state = Path("/run/repo/slices/b/state-4.json")
        repo_state = Path("/run/repo/state-6.json")
        value = {"slice_schedules": {"repo": {}}, "pre_review_checks": {"repo": [{"kind": "empirical"}]}, "telemetry_policy": {
            "agent_slice_implementation_required": True, "agent_checker_required": True, "agent_plan_gap_required": True}}
        def history(directory, contract):
            return ([(4, state, {"status": "accepted"})] if str(directory).endswith("/slices/b") else
                    [(6, repo_state, {"status": "gates-passed"})])
        workflow = SimpleNamespace(contract=lambda path: value, history=history,
            require=lambda condition, message: None if condition else self.fail(message),
            audit_slice_history=Mock(), guarded_sha=lambda path, value: "original")
        reserved = {"authorization": {"execution_order": ["b"], "starting_slices": {
            "b": {"state_path": str(state), "state_sha256": "original"}}, "write_scopes": {}},
            "record": {"authorization_path": "/run/auth.json", "authorization_sha256": "auth-sha"}}
        checks = SimpleNamespace(advance=Mock(return_value={"status": "blocked", "repairable_failures": [{"id": "check"}]}))
        repair = SimpleNamespace(advance=Mock(return_value={"status": "running"}))
        modules = {"slice_plan_gap_reservation": SimpleNamespace(pending=Mock(return_value=reserved)),
                   "slice_plan_gap_checkpoint": SimpleNamespace(publish=Mock(return_value={"path": "/run/checkpoint.json",
                                                                                          "record": {"mode": "dependency-recheck"}})),
                   "autonomous_slice_checks": checks, "autonomous_slice_gate_repair": repair}
        with patch.object(controller, "workflow", workflow), patch.object(controller, "load", side_effect=modules.get):
            result = controller.advance("/project", "/run/contract.json", "repo", "codex", "/codex", verify_models=False)
        self.assertEqual("running", result["status"])
        repair.advance.assert_called_once()

    def test_dependency_repair_resumes_without_recapturing_modified_source(self):
        state = Path("/run/repo/slices/b/state-4.json")
        gate = {"slice_id": "b", "slice_state_path": str(state), "slice_state_sha256": "original"}
        value = {"slice_schedules": {"repo": {}}, "telemetry_policy": {
            "agent_slice_implementation_required": True, "agent_checker_required": True, "agent_plan_gap_required": True}}
        def history(directory, contract):
            return ([(4, state, {"status": "accepted"})] if str(directory).endswith("/slices/b") else
                    [(7, Path("/run/repo/state-7.json"), {"status": "gates-passed", "slice_gate_reservation": gate})])
        workflow = SimpleNamespace(contract=lambda path: value, history=history,
            require=lambda condition, message: None if condition else self.fail(message),
            audit_slice_history=Mock(), guarded_sha=lambda path, value: "original")
        reserved = {"authorization": {"execution_order": ["b"], "starting_slices": {
            "b": {"state_path": str(state), "state_sha256": "original"}}, "write_scopes": {}},
            "record": {"authorization_path": "/run/auth.json", "authorization_sha256": "auth-sha"}}
        checkpoint = SimpleNamespace(publish=Mock(side_effect=AssertionError("must not recapture running author source")))
        repair = SimpleNamespace(advance=Mock(return_value={"status": "running"}))
        modules = {"slice_plan_gap_reservation": SimpleNamespace(pending=Mock(return_value=reserved)),
                   "slice_plan_gap_checkpoint": checkpoint, "autonomous_slice_gate_repair": repair}
        with patch.object(controller, "workflow", workflow), patch.object(controller, "load", side_effect=modules.get):
            result = controller.advance("/project", "/run/contract.json", "repo", "codex", "/codex", verify_models=False)
        self.assertEqual("running", result["status"])
        checkpoint.publish.assert_not_called()
        repair.advance.assert_called_once()


if __name__ == "__main__":
    unittest.main()
