"""Failed-check reservations cannot exempt unrelated historical events."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from lifecycle_context import workflow


spec = importlib.util.spec_from_file_location("ship_test_failed_check_history",
    Path(__file__).resolve().parents[2] / "lib" / "repo_history.py")
history = importlib.util.module_from_spec(spec)
spec.loader.exec_module(history)
spec = importlib.util.spec_from_file_location("ship_test_failed_check_reservation",
    Path(__file__).resolve().parents[2] / "lib" / "slice_failed_check_reservation.py")
reservation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reservation)
spec = importlib.util.spec_from_file_location("ship_test_failed_check_authorization",
    Path(__file__).resolve().parents[2] / "lib" / "slice_failed_check_authorization.py")
authorization = importlib.util.module_from_spec(spec)
spec.loader.exec_module(authorization)


def require(condition, message):
    if not condition:
        raise ValueError(message)


class FailedCheckHistoryTests(unittest.TestCase):
    def test_history_refuses_effective_exclusions_before_loading_authorization(self):
        value = {"autonomy": {}, "telemetry_policy": {"agent_slice_implementation_required": True},
                 "_read_policy": (("/repo", ("private",)),)}
        previous = {"status": "implemented"}
        event = {**previous, "slice_failed_check_reservation": {"path": "/auth", "sha256": "hash"}}
        events = [(1, Path("/run/state-1.json"), previous), (2, Path("/run/state-2.json"), event)]
        with patch.object(workflow, "guarded_resolve", side_effect=lambda path, _: Path(path)), \
             patch.object(workflow, "_load_internal") as loader:
            with self.assertRaisesRegex(ValueError, "cannot yet audit inherited read exclusions"):
                workflow.check_gate_budget_event(events, 1, ("/run/contract.json", "hash"),
                                                 SimpleNamespace(value=value, repo="repo"), None)
            loader.assert_not_called()

    def test_inherited_policy_refuses_authorization_before_loading_helpers(self):
        with patch.object(authorization, "load") as loader:
            with self.assertRaisesRegex(ValueError, "cannot yet audit inherited read exclusions"):
                authorization.verify_historical("/run/contract.json", "repo", "/evidence", "hash",
                                                inherited_policy=(("/repo", ("private",)),))
            loader.assert_not_called()

    def test_group_exit_alone_cannot_authorize_new_reservation(self):
        with self.assertRaisesRegex(ValueError, "descendant process containment"):
            reservation.require_descendant_containment()

    def test_reservation_requires_the_same_policy_as_history_audit(self):
        eligible = {"autonomy": {}, "telemetry_policy": {"agent_slice_implementation_required": True}}
        reservation.require_eligible(eligible, workflow=SimpleNamespace(require=require))
        for value in ({**eligible, "from_review": True}, {"autonomy": {}, "telemetry_policy": {}},
                      {"telemetry_policy": {"agent_slice_implementation_required": True}}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                reservation.require_eligible(value, workflow=SimpleNamespace(require=require))

    def test_retired_writers_use_stage_specific_evidence_and_live_validation(self):
        workflow = SimpleNamespace(guard_path=Mock(), guarded_exists=Mock(return_value=True),
                                   guarded_load=Mock(side_effect=[{"authorization_path": "/auth"},
                                                                  {"kind": "autonomous-slice-plan-gap-v1"}]))
        journal, agent = object(), object()
        cases = [({"phase": "implement", "slice_id": "a"}, "slice_author_preintent"),
                 ({"phase": "implement", "previous_state_path": "/s"}, "author_preintent_retry"),
                 ({"phase": "review-fix", "slice_id": "a", "action": "integration-fix",
                   "integration_checkpoint_path": "/checkpoint", "integration_checkpoint_sha256": "sha"},
                  "slice_plan_gap_preintent"),
                 ({"phase": "review-fix", "action": "plan-gap", "previous_state_path": "/s"}, "gate_author_preintent"),
                 ({"phase": "review-fix", "slice_id": "a", "previous_state_path": "/s"}, "slice_repair_preintent"),
                 ({"phase": "review-fix", "previous_state_path": "/s"}, "repair_preintent_retry"),
                 ({"phase": "gate-fix", "slice_id": "a", "previous_state_path": "/s",
                   "gate_reservation_state_path": "/r"}, "slice_gate_preintent"),
                 ({"phase": "gate-fix", "previous_state_path": "/s"}, "gate_author_preintent")]
        for start, expected in cases:
            module = SimpleNamespace(paths=Mock(return_value=(Path("/retired"),)), validate=Mock())
            with self.subTest(start=start), patch.object(reservation, "load", return_value=module) as loader:
                self.assertTrue(reservation.retired_writer(Path("/run/contract.json"), {}, "repo", start, "id",
                                                           workflow=workflow, journal=journal, agent=agent))
                loader.assert_called_once_with(expected)
                self.assertEqual({"workflow": workflow, "journal": journal, "agent": agent}, module.validate.call_args.kwargs)

    def test_manual_end_cannot_prove_author_process_exit(self):
        root = Path("/run")
        start = {"event": "phase-start", "phase": "review-fix", "phase_id": "manual", "repo": "repo"}
        end = {"event": "phase-end", "phase": "review-fix", "phase_id": "manual", "repo": "repo",
               "status": "passed", "start_sha256": "start-hash"}
        files = {str(root / "telemetry" / "manual-start.json"): start,
                 str(root / "telemetry" / "manual-end.json"): end}
        workflow = SimpleNamespace(guard_path=Mock(), guarded_exists=lambda path, value: str(path) in files
                                   or str(path) == str(root / "telemetry"),
                                   guarded_names=lambda path, value: ["manual-start.json"],
                                   guarded_load=lambda path, value: files[str(path)],
                                   guarded_sha=lambda path, value: "start-hash", require=require)
        agent = SimpleNamespace(inspect=Mock())
        for policy in ({}, {"agent_repair_required": True}):
            with self.subTest(policy=policy), self.assertRaisesRegex(ValueError, "without a bound operation"):
                reservation.require_settled_writers(root / "contract.json", {"telemetry_policy": policy}, "repo",
                                                     workflow=workflow, journal=object(), agent=agent)
        agent.inspect.assert_not_called()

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
