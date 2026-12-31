"""A confirmed dependent failure is routed to its original bounded repair."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


PATH = Path(__file__).resolve().parents[2] / "lib" / "autonomous_slice_failed_check.py"
SPEC = importlib.util.spec_from_file_location("failed_check_dependency_test", PATH)
controller = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(controller)
SPEC = importlib.util.spec_from_file_location("failed_check_schedule_test", PATH.with_name("autonomous_schedule.py"))
schedule = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(schedule)


class FailedCheckDependencyTests(unittest.TestCase):
    def test_scheduler_records_confirmed_attribution_before_repair(self):
        value = {"slice_schedules": {"repo": ["a"]},
                 "telemetry_policy": {"agent_slice_implementation_required": True}}
        result = {"status": "blocked", "phase_status": "failed", "phase_id": "check",
                  "technical_retries_used": 1, "technical_retries_limit": 2}
        attribution = SimpleNamespace(advance=Mock(return_value={"status": "attributed", "attribution_path": "/proof",
                                                                  "attribution_sha256": "sha"}))
        authorizer = SimpleNamespace(publish=Mock(return_value={"path": "/auth", "sha256": "auth-sha"}),
                                     PublicationUncertain=type("PublicationUncertain", (Exception,), {}))
        reservation = SimpleNamespace(reserve=Mock(return_value={"status": "reserved", "state_path": "/state"}))
        modules = {"slice_failed_check_attribution": attribution, "slice_failed_check_authorization": authorizer,
                   "slice_failed_check_reservation": reservation}
        with patch.object(schedule.workflow, "read_policy", return_value=()), \
             patch.object(schedule, "load", side_effect=modules.get):
            observed = schedule.attribute_sliced_failure("/project", "/contract", value, "repo", "codex", "/host",
                                                          "gates", result)
        self.assertEqual("recorded", observed["status"])
        self.assertEqual("/state", observed["reservation_path"])
        self.assertEqual({"used": 1, "limit": 2, "remaining": 1}, observed["failed_check_budget"])
        reservation.reserve.assert_called_once()
        reservation.reserve.side_effect = RuntimeError("authorization publication cannot be confirmed")
        with patch.object(schedule.workflow, "read_policy", return_value=()), \
             patch.object(schedule, "load", side_effect=modules.get):
            uncertain = schedule.attribute_sliced_failure("/project", "/contract", value, "repo", "codex", "/host",
                                                           "gates", result)
        self.assertEqual(("uncertain", True, "inspect-evidence"),
                         (uncertain["status"], uncertain["reconciliation_required"], uncertain["next_action"]))

    def run_step(self, result, *, gate=None):
        state = Path("/run/repo/slices/b/state-4.json")
        value = {"pre_review_checks": {"repo": [{"kind": "empirical"}]}}
        event = {"status": "accepted"}
        repo_event = {"status": "implemented"}
        if gate:
            repo_event["slice_gate_reservation"] = gate
        def history(directory, _):
            return ([(4, state, event)] if str(directory).endswith("/slices/b") else
                    [(6, Path("/run/repo/state-6.json"), repo_event)])
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow = SimpleNamespace(contract=lambda _: value, history=history, require=require,
                                   audit_slice_history=Mock(), guarded_sha=lambda *_: "original")
        reserved = {"authorization": {"execution_order": ["b"], "write_scopes": {}, "starting_slices": {
            "b": {"state_path": str(state), "state_sha256": "original"}}}}
        checkpoint = SimpleNamespace(publish=Mock(return_value={"path": "/run/checkpoint.json",
                                                                  "record": {"mode": "dependency-recheck"}}))
        checks = SimpleNamespace(advance=Mock(return_value=result))
        repair = SimpleNamespace(advance=Mock(return_value={"status": "running", "phase_id": "gate-repair"}))
        binding = SimpleNamespace(active_checkpoint=Mock(return_value={"path": "/run/checkpoint.json"}))
        modules = {"slice_failed_check_reservation": SimpleNamespace(pending=lambda *_: reserved),
                   "slice_failed_check_checkpoint": checkpoint, "autonomous_slice_checks": checks,
                   "autonomous_slice_gate_repair": repair, "slice_dependency_failure": binding}
        with patch.object(controller, "workflow", workflow), patch.object(controller, "load", side_effect=modules.get):
            outcome = controller.advance("/project", "/run/contract.json", "repo", "codex", "/codex", verify_models=False)
        return outcome, checkpoint, checks, repair, binding

    def test_confirmed_failure_is_sent_to_the_author(self):
        result, checkpoint, checks, repair, _ = self.run_step(
            {"status": "blocked", "phase_status": "failed", "repairable_failures": [{"id": "check"}]})
        self.assertEqual("gate-repair", result["phase_id"])
        checkpoint.publish.assert_called_once()
        checks.advance.assert_called_once()
        repair.advance.assert_called_once()

    def test_existing_reservation_is_rejoined_without_repeating_the_check(self):
        gate = {"slice_id": "b", "slice_state_path": "/run/repo/slices/b/state-4.json", "slice_state_sha256": "original"}
        result, checkpoint, checks, repair, binding = self.run_step({}, gate=gate)
        self.assertEqual("gate-repair", result["phase_id"])
        binding.active_checkpoint.assert_called_once()
        checkpoint.publish.assert_not_called()
        checks.advance.assert_not_called()
        repair.advance.assert_called_once()

    def test_unconfirmed_failure_does_not_dispatch(self):
        result, _, _, repair, _ = self.run_step({"status": "blocked", "repairable_failures": [{"id": "check"}]})
        self.assertEqual("blocked", result["status"])
        repair.advance.assert_not_called()


if __name__ == "__main__":
    unittest.main()
