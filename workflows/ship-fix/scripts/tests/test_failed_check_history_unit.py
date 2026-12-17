"""Failed-check reservations cannot exempt unrelated historical events."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


spec = importlib.util.spec_from_file_location("ship_test_failed_check_history",
    Path(__file__).resolve().parents[2] / "lib" / "repo_history.py")
history = importlib.util.module_from_spec(spec)
spec.loader.exec_module(history)
spec = importlib.util.spec_from_file_location("ship_test_failed_check_reservation",
    Path(__file__).resolve().parents[2] / "lib" / "slice_failed_check_reservation.py")
reservation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reservation)


def require(condition, message):
    if not condition:
        raise ValueError(message)


class FailedCheckHistoryTests(unittest.TestCase):
    def test_reservation_requires_the_same_policy_as_history_audit(self):
        eligible = {"autonomy": {}, "telemetry_policy": {"agent_slice_implementation_required": True}}
        reservation.require_eligible(eligible, workflow=SimpleNamespace(require=require))
        for value in ({**eligible, "from_review": True}, {"autonomy": {}, "telemetry_policy": {}},
                      {"telemetry_policy": {"agent_slice_implementation_required": True}}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                reservation.require_eligible(value, workflow=SimpleNamespace(require=require))

    def test_budget_grant_cannot_inject_reservation_into_ready_state(self):
        names = ("absolute_file", "accept_review_findings", "audit_review_deferral", "guarded_load", "manifest",
                 "prior_lifecycle_event", "recorded_binding_recheck", "sha")
        access = SimpleNamespace(**{name: Mock() for name in names}, require=require)
        access.recorded_binding_recheck.return_value = False
        state = SimpleNamespace(timestamp=Mock())
        first = {"status": "ready", "at": "before"}
        second = {"status": "ready", "at": "after", "budget_grant_applied": True,
                  "slice_failed_check_reservation": {"path": "forged", "sha256": "forged"}}
        events = [(1, Path("/run/state-1.json"), first), (2, Path("/run/state-2.json"), second)]
        with self.assertRaisesRegex(ValueError, "Invalid failed-check reservation transition"):
            history.audit_transition_counters("/run/contract.json", {}, "repo", events, set(), access=access,
                state=state, transitions={"ready": set()}, terminal=set(), review_limit=3)

    def test_unrelated_same_state_event_is_not_exempt_from_operation_audit(self):
        names = ("applied_findings", "bound", "check_event_seals", "event_manifest", "slice_repair_recovery",
                 "slice_plan_gap_recovery", "validate_repo_finding_freshness", "validate_repo_partial_retry",
                 "audit_static_preflight", "audit_agent_implementation", "audit_agent_repair", "audit_agent_gate_repair",
                 "audit_agent_review", "audit_agent_assessment", "audit_agent_matrix_refresh", "audit_autonomy_scope",
                 "audit_non_git_inventory", "audit_git_worktree_inventory")
        access = SimpleNamespace(**{name: Mock() for name in names}, require=require)
        first = {"status": "ready", "artifact_hashes": {}}
        second = {"status": "ready", "artifact_hashes": {}, "budget_grant_applied": True,
                  "slice_failed_check_reservation": {"path": "forged", "sha256": "forged"}}
        events = [(1, Path("/run/state-1.json"), first), (2, Path("/run/state-2.json"), second)]
        history.audit_recovery_seals("/run/contract.json", {}, "repo", events, access=access)
        self.assertEqual(2, access.audit_agent_review.call_count)
        self.assertEqual(2, access.audit_autonomy_scope.call_count)


if __name__ == "__main__":
    unittest.main()
