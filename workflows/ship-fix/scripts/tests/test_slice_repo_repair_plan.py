"""Route real whole-repository findings to their accepted slice owners."""

import importlib.util
import copy
import json
from datetime import datetime, timezone
from pathlib import Path
import unittest
from unittest.mock import patch

from test_slice_recovery import SliceRecoveryTests, workflow


path = Path(__file__).resolve().parents[2] / "lib/slice_repo_repair_plan.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_repo_repair_plan", path)
plan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plan)


class SliceRepoRepairPlanTests(SliceRecoveryTests):
    def test_routes_findings_to_original_slice_authors(self):
        self.start_repo_recovery()
        result = plan.inspect(self.contract, "api", workflow=workflow)
        self.assertEqual("ready", result["status"])
        self.assertEqual({"api-1": ["a"], "api-2": ["b"]},
                         {item["id"]: item["owner_slices"] for item in result["findings"]})
        self.assertEqual(["a", "b"], result["edited_slices"])
        self.assertEqual("author-a", result["accepted_slices"]["a"]["author_agent_id"])
        self.assertEqual("author-b", result["accepted_slices"]["b"]["author_agent_id"])
        self.assertEqual(workflow.sha(self.repo_before_path), result["state_sha256"])

    def test_refuses_source_drift_without_changing_user_work(self):
        self.start_repo_recovery()
        (self.repo / "a.txt").write_text("user change after review\n")
        with self.assertRaises(ValueError):
            plan.inspect(self.contract, "api", workflow=workflow)
        self.assertEqual("user change after review\n", (self.repo / "a.txt").read_text())

    def test_tracks_accepted_dependents_of_a_repaired_slice(self):
        self.start_repo_recovery(finding_names=("a",))
        result = plan.inspect(self.contract, "api", workflow=workflow)
        self.assertEqual(["a"], result["edited_slices"])
        self.assertEqual(["b"], result["dependent_slices"])
        self.assertEqual(["a", "b"], result["execution_order"])

    def test_refuses_source_changes_during_routing(self):
        self.start_repo_recovery()
        original = workflow.fresh
        changed = False
        def capture_then_change(*args, **kwargs):
            nonlocal changed
            result = original(*args, **kwargs)
            if not changed:
                changed = True
                (self.repo / "a.txt").write_text("changed during routing\n")
            return result
        with patch.object(workflow, "fresh", side_effect=capture_then_change):
            with self.assertRaises(ValueError):
                plan.inspect(self.contract, "api", workflow=workflow)
        self.assertTrue(changed)

    def test_retains_unowned_findings_for_routing(self):
        self.start_repo_recovery(finding_names=("doc",))
        result = plan.inspect(self.contract, "api", workflow=workflow)
        self.assertEqual("needs-routing", result["status"])
        self.assertEqual([{"finding_id": "api-1", "path": "doc.txt", "candidate_slices": []}], result["unresolved"])
        self.assertEqual([], result["edited_slices"])

    def test_run_evidence_anchor_is_not_treated_as_source(self):
        self.start_repo_recovery(finding_names=("gate",))
        result = plan.inspect(self.contract, "api", workflow=workflow)
        self.assertEqual("needs-routing", result["status"])
        self.assertEqual("run-evidence", result["findings"][0]["anchor"])
        self.assertEqual([], result["findings"][0]["candidate_slices"])

    def test_deferral_is_preserved_and_excluded_from_repair(self):
        self.start_repo_recovery(suggestion_first=True)
        path, previous = workflow.history(self.run / "api")[-1][1:]
        review = previous["review_path"]
        decision = self.artifact(workflow="fix", contract_sha256=workflow.sha(self.contract), approved_by="user",
            approval_question="Defer api-1?", user_authorization="Defer api-1", reason="Later task",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(path),
            previous_state_sha256=workflow.sha(path), review_path=review, review_sha256=workflow.sha(review),
            review_round=1, finding_id="api-1", source_fingerprint=previous["source_fingerprint"])
        self.repo_move("needs-fix", review_deferral_path=self.save("defer-api-1.json", decision))
        result = plan.inspect(self.contract, "api", workflow=workflow)
        self.assertEqual({"api-1": "deferred", "api-2": "repair"}, {item["id"]: item["action"] for item in result["findings"]})
        self.assertEqual(["b"], result["edited_slices"])

    def test_published_routing_is_idempotent_and_immutable(self):
        self.start_repo_recovery()
        journal = workflow._load_internal("operation_journal")
        result = plan.publish(self.contract, "api", workflow=workflow, journal=journal)
        self.assertEqual("ready", result["status"])
        self.assertEqual(workflow.sha(result["path"]), result["sha256"])
        self.assertEqual(result, plan.publish(self.contract, "api", workflow=workflow, journal=journal))
        self.assertEqual(result["record"], plan.verify_historical(self.contract, "api", result["path"], result["sha256"], workflow=workflow))
        (self.repo / "a.txt").write_text("later work\n")
        self.assertEqual(result["record"], plan.verify_historical(self.contract, "api", result["path"], result["sha256"], workflow=workflow))
        Path(result["path"]).write_text("{}")
        with self.assertRaises(ValueError):
            plan.verify_historical(self.contract, "api", result["path"], result["sha256"], workflow=workflow)

    def test_historical_routing_survives_later_reaccepted_slice(self):
        self.start_repo_recovery(finding_names=("a",))
        journal = workflow._load_internal("operation_journal")
        result = plan.publish(self.contract, "api", workflow=workflow, journal=journal)
        self.authorize_repo_slice_repairs(edit_paths={"a": ["a.txt"]}, recertify=("b",))
        self.repair_repo_slice("a")
        self.assertNotEqual(result["record"]["accepted_slices"]["a"]["path"], str(self.slice_latest("a")[0]))
        self.assertEqual(result["record"], plan.verify_historical(self.contract, "api", result["path"], result["sha256"], workflow=workflow))

    def test_historical_routing_rederives_owners_and_budget(self):
        self.start_repo_recovery()
        journal = workflow._load_internal("operation_journal")
        result = plan.publish(self.contract, "api", workflow=workflow, journal=journal)
        path = Path(result["path"])
        for label in ("owner", "budget", "deferred"):
            with self.subTest(label=label):
                altered = copy.deepcopy(result["record"])
                if label == "owner":
                    altered["findings"][0]["owner_slices"] = ["b"]
                elif label == "budget":
                    altered["budget"]["remaining_passes"] += 1
                else:
                    altered["budget"]["deferred_finding_ids"] = ["api-1"]
                    altered["budget"]["repair_finding_ids"] = ["api-2"]
                path.write_text(json.dumps(altered))
                with self.assertRaises(ValueError):
                    plan.verify_historical(self.contract, "api", path, workflow.sha(path), workflow=workflow)

    def test_existing_repair_reservation_is_not_replaced(self):
        self.start_repo_recovery()
        budget = workflow.review_budget_status(self.contract, "api")
        with patch.object(workflow, "review_budget_status", return_value={**budget, "reserved_passes": 1}):
            result = plan.inspect(self.contract, "api", workflow=workflow)
        self.assertEqual("blocked", result["status"])
        self.assertIn("reservation", result["reason"])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(loader.loadTestsFromName(name, SliceRepoRepairPlanTests) for name in (
        "test_routes_findings_to_original_slice_authors", "test_refuses_source_drift_without_changing_user_work",
        "test_tracks_accepted_dependents_of_a_repaired_slice", "test_refuses_source_changes_during_routing",
        "test_retains_unowned_findings_for_routing", "test_run_evidence_anchor_is_not_treated_as_source",
        "test_deferral_is_preserved_and_excluded_from_repair", "test_published_routing_is_idempotent_and_immutable",
        "test_historical_routing_survives_later_reaccepted_slice", "test_historical_routing_rederives_owners_and_budget",
        "test_existing_repair_reservation_is_not_replaced"))
