"""A dependent check failure spends one shared repair attempt and rejoins it."""

from contextlib import nullcontext
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


PATH = Path(__file__).resolve().parents[2] / "lib" / "slice_gate_reservation.py"
SPEC = importlib.util.spec_from_file_location("failed_gate_reservation_test", PATH)
reservation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reservation)


class FailedCheckGateReservationTests(unittest.TestCase):
    def test_same_failure_rejoins_without_spending_another_attempt(self):
        contract = Path("/run/contract.json")
        slice_state = Path("/run/repo/slices/b/state-4.json")
        dependency = {"path": "/run/checkpoint.json", "sha256": "checkpoint-sha"}
        failure_record = {"state_path": str(slice_state), "state_sha256": "slice-sha", "dependency_checkpoint": dependency,
                          "failures": [{"source_path": "/run/source.json"}], "artifact_hashes": {"/run/source.json": "source-sha"}}
        published = {"path": "/run/failure.json", "sha256": "failure-sha", "record": failure_record}
        failed_reference = {"path": "/run/auth.json", "sha256": "auth-sha"}
        original = {"status": "implemented", "gate_fix_count": 1, "slice_failed_check_reservation": failed_reference,
                    "artifact_hashes": {}}
        events = [(1, Path("/run/repo/state-1.json"), original)]
        slice_event = {"status": "accepted", "touched": ["b.txt"]}
        checkpoint = {"kind": "autonomous-slice-failed-check-checkpoint-v1"}
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        def history(directory, value):
            return [(4, slice_state, slice_event)] if str(directory).endswith("/slices/b") else events
        def write_once(path, event, **_):
            events.append((len(events) + 1, Path(path), event))
        def budget(*_):
            count = events[-1][2]["gate_fix_count"]
            return {"gate_fix_budget": {"limit": 3, "current_used_attempts": count,
                                        "cumulative_used_attempts": count, "remaining_attempts": 3 - count}}
        workflow = SimpleNamespace(contract=lambda *_: {"autonomy": {}, "telemetry_policy": {
                "agent_slice_implementation_required": True}}, require=require,
            repo_handoffs=SimpleNamespace(consumer_locks=lambda *_args, **_kwargs: []),
            prepare_run_artifact=lambda *_: nullcontext(), history=history, check_related_budgets=lambda *_: None,
            validate_history=budget, guarded_load=lambda path, value: checkpoint,
            guarded_sha=lambda path, value: "slice-sha" if Path(path) == slice_state else "other-sha",
            capture_policy=lambda *_: ([], []), fresh=Mock(), extend_seals=lambda *_: {}, guard_path=lambda *_: None,
            state=SimpleNamespace(write_once=write_once))
        checks = SimpleNamespace(journal=SimpleNamespace(autonomous_deadline=lambda *_: None,
                                                          acquire_repository_locks=lambda *_args, **_kwargs: []))
        failure = SimpleNamespace(publish=lambda *_args, **_kwargs: published,
            verify_historical=lambda *_args, **_kwargs: failure_record,
            dependency_module=lambda: SimpleNamespace(active_checkpoint=lambda *_args, **_kwargs: dependency))
        first = reservation.reserve("/project", contract, "repo", "b", workflow=workflow, checks=checks, failure=failure)
        second = reservation.reserve("/project", contract, "repo", "b", workflow=workflow, checks=checks, failure=failure)
        self.assertEqual(first["state_path"], second["state_path"])
        self.assertEqual(2, len(events))
        self.assertEqual(2, events[-1][2]["gate_fix_count"])
        self.assertEqual(1, events[-1][2]["gate_fix_budget"]["remaining_attempts"])


if __name__ == "__main__":
    unittest.main()
