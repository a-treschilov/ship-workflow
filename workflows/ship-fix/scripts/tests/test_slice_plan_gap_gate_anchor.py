"""A gate reservation must not transfer plan-gap authority to unrelated states."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch


PATH = Path(__file__).resolve().parents[2] / "lib" / "slice_plan_gap_reservation.py"
SPEC = importlib.util.spec_from_file_location("plan_gap_gate_anchor", PATH)
reservation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reservation)


class GateReservationAnchorTests(unittest.TestCase):
    def test_only_a_sealed_budget_reservation_can_extend_the_anchor(self):
        workflow = SimpleNamespace(guarded_sha=lambda path, value: "previous-hash")
        previous = {"status": "gates-passed", "sequence": 4, "gate_fix_count": 0,
                    "artifact_hashes": {"contract": "contract-hash"}, "scope": ["a"]}
        ref = {"path": "failure", "sha256": "failure-hash", "slice_id": "a",
               "slice_state_path": "slice-state", "slice_state_sha256": "slice-hash"}
        current = {**previous, "sequence": 5, "gate_fix_count": 1,
                   "slice_gate_reservation": ref, "gate_fix_budget": {"remaining_attempts": 1},
                   "artifact_hashes": {"contract": "contract-hash", "previous": "previous-hash",
                                       "failure": "failure-hash"}}
        check = lambda event: reservation.gate_reservation_successor("previous", previous, event,
                                                                       value={}, workflow=workflow)
        self.assertTrue(check(current))
        self.assertFalse(check({**current, "scope": ["b"]}))
        self.assertFalse(check({**current, "gate_fix_count": 0}))
        self.assertFalse(check({**current, "artifact_hashes": {"failure": "failure-hash"}}))
        self.assertFalse(check({**current, "slice_gate_reservation": {**ref, "sha256": "other"}}))
        self.assertFalse(check({**current, "status": "needs-fix"}))

    def test_pending_reservation_stays_bound_to_original_state_after_gate_reservations(self):
        anchor = Path("/run/repo/state-4.json")
        ref = {"path": "failure", "sha256": "failure-hash", "slice_id": "a",
               "slice_state_path": "slice-state", "slice_state_sha256": "slice-hash"}
        previous = {"status": "gates-passed", "sequence": 4, "gate_fix_count": 0,
                    "artifact_hashes": {"contract": "contract-hash"}}
        current = {**previous, "sequence": 5, "gate_fix_count": 1, "slice_gate_reservation": ref,
                   "gate_fix_budget": {"remaining_attempts": 1},
                   "artifact_hashes": {"contract": "contract-hash", str(anchor): "anchor-hash",
                                       "failure": "failure-hash"}}
        workflow = SimpleNamespace(contract=lambda path: {}, guarded_resolve=lambda path, value: path,
                                   guard_path=lambda path, value: None, guarded_exists=lambda path, value: True,
                                   guarded_names=lambda path, value: ["anchor-hash-assessment.json"],
                                   guarded_sha=lambda path, value: "anchor-hash" if path == anchor else "reservation-hash",
                                   require=lambda ok, message: None if ok else self.fail(message))
        events = [(4, anchor, previous), (5, Path("/run/repo/state-5.json"), current)]
        with patch.object(reservation, "verify_historical", return_value={"anchor": True}) as verify:
            self.assertEqual({"anchor": True}, reservation.pending("/run/contract.json", "repo",
                                                                     workflow=workflow, events=events))
            self.assertEqual(anchor, verify.call_args.args[4])
        events[-1][2]["scope"] = ["unauthorized"]
        workflow.guarded_names = lambda path, value: []
        self.assertIsNone(reservation.pending("/run/contract.json", "repo", workflow=workflow, events=events))


if __name__ == "__main__":
    unittest.main()
