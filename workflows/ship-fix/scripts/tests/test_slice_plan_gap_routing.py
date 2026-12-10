"""Checker gaps route to real contributors and preserve dependency order."""

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock

path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_routing.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_plan_gap_routing", path)
routing = importlib.util.module_from_spec(spec)
spec.loader.exec_module(routing)


class SlicePlanGapRoutingTests(unittest.TestCase):
    def setUp(self):
        self.schedule = {"slices": [
            {"id": "a", "contributions": [{"criterion_id": "c1"}], "depends_on": []},
            {"id": "b", "contributions": [{"criterion_id": "c1"}, {"criterion_id": "c2"}], "depends_on": ["a"]},
            {"id": "c", "contributions": [{"criterion_id": "c3"}], "depends_on": ["b"]},
            {"id": "d", "contributions": [{"criterion_id": "c4"}], "depends_on": []},
        ]}
        self.plan = {"groups": [["a", "d"], ["b"], ["c"]]}

    def test_shared_criterion_dispatches_each_contributor_and_rechecks_downstream(self):
        result = routing.route(self.schedule, self.plan, ["c1"])
        self.assertEqual({"c1": ["a", "b"]}, result["criterion_slices"])
        self.assertEqual(["a", "b"], result["edited_slices"])
        self.assertEqual(["c"], result["dependent_slices"])
        self.assertEqual(["a", "b", "c"], result["execution_order"])

    def test_merged_criteria_do_not_dispatch_the_same_slice_twice(self):
        result = routing.route(self.schedule, self.plan, ["c1", "c2"])
        self.assertEqual(["a", "b", "c"], result["execution_order"])
        self.assertEqual(["b"], result["criterion_slices"]["c2"])

    def test_approved_later_criterion_routes_to_all_original_scopes(self):
        result = routing.route(self.schedule, self.plan, ["new"], {"new"})
        self.assertEqual({"new": ["a", "b", "c", "d"]}, result["criterion_slices"])
        self.assertEqual(["a", "d", "b", "c"], result["execution_order"])
        self.assertEqual([], result["dependent_slices"])
        with self.assertRaisesRegex(ValueError, "no contributing slice"):
            routing.route(self.schedule, self.plan, ["foreign"], {"new"})

    def test_historical_routing_excludes_requirements_approved_after_its_state(self):
        from datetime import datetime
        original, first, later = ({"id": identifier} for identifier in ("original", "first", "later"))
        value = {"criteria": [original, first, later], "_fix_amendments": [
            {"at": "2026-01-01T00:00:01+00:00", "criteria": [first]},
            {"at": "2026-01-01T00:00:03+00:00", "criteria": [later]}]}
        workflow = Mock()
        workflow.timestamp.side_effect = datetime.fromisoformat
        historical = routing.effective_at(value, "2026-01-01T00:00:02+00:00", workflow=workflow)
        self.assertEqual([original, first], historical["criteria"])
        self.assertEqual(value["_fix_amendments"][:1], historical["_fix_amendments"])
        self.assertEqual([original, first, later], value["criteria"])

    def test_unknown_criterion_and_inconsistent_schedules_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "no contributing slice"):
            routing.route(self.schedule, self.plan, ["unknown"])
        with self.assertRaisesRegex(ValueError, "differ from the schedule"):
            routing.route(self.schedule, {"groups": [["a"], ["a"]]}, ["c1"])
        with self.assertRaisesRegex(ValueError, "nonempty and unique"):
            routing.route(self.schedule, self.plan, ["c1", "c1"])
        with self.assertRaisesRegex(ValueError, "violates its dependencies"):
            routing.route(self.schedule, {"groups": [["b"], ["a", "d"], ["c"]]}, ["c1"])

    def test_observation_binds_checker_budget_and_each_accepted_slice(self):
        value = {"run_id": "r", "repos": ["api"], "slice_schedules": {"api": {"path": "/run/schedule"}},
                 "criteria": [{"id": "c1", "repos": ["api"]}], "telemetry_policy": {
                     "agent_slice_implementation_required": True, "agent_checker_required": True,
                     "agent_plan_gap_required": True}}
        gap = {"requirements_match": True, "criteria": [{"criterion_id": "c1", "implementation": "partial",
                "verification": "unverified", "reason": "incomplete", "evidence_paths": []}]}
        gate = {"slices": {item["id"]: "slice-" + item["id"] for item in self.schedule["slices"]}}
        previous = {"status": "gates-passed", "slice_gate_path": "/run/gate", "source_manifest": "/run/source",
                    "artifact_hashes": {"/run/gate": "gate-sha"}}
        state_path = Path("/run/api/state.json")
        slices = {item["id"]: (Path("/run/api/slices") / item["id"] / "state.json",
                  {"status": "accepted", "author_agent_id": "author-" + item["id"]}) for item in self.schedule["slices"]}
        workflow = Mock()
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow.require.side_effect = require
        workflow.contract.return_value = value
        def history(path, _value):
            path = Path(path)
            if path == Path("/run/api"):
                return [(1, state_path, previous)]
            ref, event = slices[path.name]
            return [(1, ref, event)]
        workflow.history.side_effect = history
        hashes = {"/run/contract.json": "contract-sha", str(state_path): "state-sha", "/run/gap": "gap-sha",
                  "/run/gate": "gate-sha", "/run/schedule": "schedule-sha"}
        hashes.update({str(ref): "slice-" + key for key, (ref, _) in slices.items()})
        workflow.guarded_sha.side_effect = lambda path, _value: hashes[str(path)]
        workflow.guarded_load.side_effect = lambda path, _value: gap if str(path) == "/run/gap" else gate
        workflow.criteria_for.return_value = [{"id": "c1"}]
        workflow.review_budget_status.return_value = {"status": "valid", "state_sha256": "state-sha",
            "source_matches_state": True, "exhausted": False, "remaining_passes": 2}
        workflow.checked_slice_schedule.return_value = (self.schedule, {**self.plan, "schedule_sha256": "schedule-sha"})
        observed = routing.inspect("/run/contract.json", "api", "/run/gap", workflow=workflow)
        self.assertEqual("ready", observed["status"])
        self.assertEqual(["a", "b", "c"], observed["execution_order"])
        self.assertEqual("author-a", observed["accepted_slices"]["a"]["author_agent_id"])
        workflow.agent_assessment_proof.assert_called_once()
        self.assertEqual(2, workflow.fresh_non_git_inventory.call_count)
        gate["slices"]["a"] = "tampered"
        with self.assertRaisesRegex(ValueError, "author or gate changed"):
            routing.inspect("/run/contract.json", "api", "/run/gap", workflow=workflow)
        gate["slices"]["a"] = "slice-a"
        workflow.review_budget_status.return_value["remaining_passes"] = 0
        workflow.review_budget_status.return_value["exhausted"] = True
        stopped = routing.inspect("/run/contract.json", "api", "/run/gap", workflow=workflow)
        self.assertEqual("blocked", stopped["status"])


if __name__ == "__main__":
    unittest.main()
