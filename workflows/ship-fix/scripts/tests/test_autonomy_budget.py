"""Exercise pre-authorized budgets through real lifecycle transitions."""

import unittest
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from lifecycle_fixtures import LifecycleFixture
from lifecycle_context import workflow
from slice_fixtures import SliceLifecycleFixture


def authorization():
    return {"approved_by": "user", "user_authorization": "Run this approved scope autonomously",
            "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
            "gate_fix_limit": 3, "technical_retries": 3, "deadline_seconds": 86400}


class AutonomousRepositoryBudgetTests(LifecycleFixture, unittest.TestCase):
    def enable_autonomy(self):
        self.c["autonomy"] = authorization()
        self.save("contract.json", self.c)

    def test_preflight_recovery_budget_is_optional_nonnegative_integer(self):
        self.enable_autonomy()
        workflow.contract(self.contract)
        for valid in (0, 2):
            self.c["autonomy"]["preflight_recovery_retries"] = valid
            self.save("contract.json", self.c)
            workflow.contract(self.contract)
        for invalid in (True, -1, 1.5, "2"):
            with self.subTest(invalid=invalid):
                self.c["autonomy"]["preflight_recovery_retries"] = invalid
                self.save("contract.json", self.c)
                with self.assertRaisesRegex(ValueError, "preflight_recovery_retries"):
                    workflow.contract(self.contract)

    def test_contract_requires_explicit_complete_authorization(self):
        self.enable_autonomy()
        workflow.contract(self.contract)
        for field, invalid in (("approved_by", "agent"), ("user_authorization", ""),
                               ("review_fix_limit", True), ("slice_review_fix_limit", -1),
                               ("gate_fix_limit", -1), ("technical_retries", 1.5), ("deadline_seconds", 0)):
            with self.subTest(field=field):
                original = self.c["autonomy"][field]
                self.c["autonomy"][field] = invalid
                self.save("contract.json", self.c)
                with self.assertRaises(ValueError):
                    workflow.contract(self.contract)
                self.c["autonomy"][field] = original
        self.c["autonomy"].pop("approved_at")
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "autonomy authorization"):
            workflow.contract(self.contract)
        self.c["autonomy"] = None
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "autonomy authorization"):
            workflow.contract(self.contract)

    def test_cross_repo_checker_policy_requires_a_real_boolean_and_operation_bound_checker(self):
        self.enable_autonomy()
        self.c["telemetry_policy"] = {"repair_phase_required": True, "cross_repo_checker_binding_required": True}
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "operation-bound checker"):
            workflow.contract(self.contract)
        self.c["telemetry_policy"]["agent_checker_required"] = True
        self.save("contract.json", self.c)
        workflow.contract(self.contract)
        self.c["telemetry_policy"]["cross_repo_checker_binding_required"] = "true"
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "cross_repo_checker_binding_required"):
            workflow.contract(self.contract)

    def test_bound_plan_gap_policy_requires_checker_and_repair_telemetry(self):
        self.enable_autonomy()
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_plan_gap_required": True}
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "operation-bound checker"):
            workflow.contract(self.contract)
        self.c["telemetry_policy"]["agent_checker_required"] = True
        self.save("contract.json", self.c)
        workflow.contract(self.contract)
        self.c["telemetry_policy"]["agent_plan_gap_required"] = "true"
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "agent_plan_gap_required must be boolean"):
            workflow.contract(self.contract)

    def test_preapproved_review_limit_applies_to_transitions_and_audit(self):
        self.enable_autonomy()
        self.ready()
        self.implement()
        for number in range(8):
            self.move("reviewed", review_path=self.review())
            self.source.write_text(f"repair {number}\n")
            self.move("edited-unverified", action="plan-gap")
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.move("reviewed", review_path=self.review())
        audit = workflow.validate_history(self.contract, "api")
        self.assertEqual((8, 8), (audit["review_fix_count"], audit["review_fix_limit"]))
        self.assertTrue(workflow.review_budget_status(self.contract, "api")["exhausted"])
        self.source.write_text("ninth repair\n")
        with self.assertRaisesRegex(ValueError, "budget exhausted"):
            self.move("edited-unverified", action="plan-gap")

    def test_explicit_zero_budgets_are_honored(self):
        self.enable_autonomy()
        self.c["autonomy"].update(review_fix_limit=0, slice_review_fix_limit=0, gate_fix_limit=0, technical_retries=0)
        self.save("contract.json", self.c)
        self.ready()
        budget = workflow.review_budget_status(self.contract, "api")
        self.assertEqual((0, 0), (budget["limit"], budget["gate_fix_budget"]["limit"]))
        self.assertTrue(budget["exhausted"])

    def test_future_authorization_cannot_authorize_existing_work(self):
        self.enable_autonomy()
        self.c["autonomy"]["approved_at"] = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "authorization postdates lifecycle"):
            self.move("initialized")
        self.assertFalse((self.run / "api/state-1.json").exists())

    def test_gate_limit_is_applied_and_history_is_audited(self):
        self.enable_autonomy()
        self.ready()
        self.implement()
        for number in range(3):
            self.move("reviewed", review_path=self.review())
            failed = self.evidence("gate.tests", status="failed")
            self.source.write_text(f"gate repair {number}\n")
            self.move("edited-unverified", action="gate-fix", gate_failure_path=failed)
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        budget = workflow.validate_history(self.contract, "api")["gate_fix_budget"]
        self.assertEqual((3, 3, 0), (budget["limit"], budget["cumulative_used_attempts"], budget["remaining_attempts"]))
        self.move("reviewed", review_path=self.review())
        failed = self.evidence("gate.tests", status="failed")
        self.source.write_text("fourth gate repair\n")
        with self.assertRaisesRegex(ValueError, "Gate-fix budget exhausted"):
            self.move("edited-unverified", action="gate-fix", gate_failure_path=failed)

    def test_completion_reports_authorized_limits(self):
        self.enable_autonomy()
        self.ready()
        self.implement()
        self.verify()
        workflow.complete(self.contract, str(self.run / "completion.json"))
        certificate = json.loads((self.run / "completion.json").read_text())
        repo = certificate["repos"]["api"]
        self.assertEqual(8, repo["review_budget"]["standard_limit"])
        self.assertEqual(8, repo["review_budget"]["effective_limit"])
        self.assertEqual(3, repo["gate_fix_budget"]["limit"])

    def test_successor_deducts_prior_work_from_authorized_limit(self):
        self.enable_autonomy()
        self.c["budget_work_items"] = {"api": "work-1"}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        for number in range(4):
            self.move("reviewed", review_path=self.review())
            self.source.write_text(f"earlier repair {number}\n")
            self.move("edited-unverified", action="plan-gap")
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        predecessor = self.contract
        audit = workflow.validate_history(predecessor, "api")
        self.new_budget_run("successor", predecessor=predecessor)
        self.c["budget_continuity"][0].update(used_passes=audit["review_fix_count"],
                                               effective_limit=audit["review_fix_limit"])
        self.save("contract.json", self.c)
        self.ready()
        result = workflow.review_budget_status(self.contract, "api")
        self.assertEqual((4, 4, 4), (result["limit"], result["remaining_passes"], result["historical_used_passes"]))

    def test_multiple_independent_histories_consume_the_new_authorized_limit(self):
        self.enable_autonomy()
        sources, audits = [], {}
        for number, (used, limit) in enumerate(((2, 8), (2, 4), (0, 0)), 1):
            run = self.root / f"independent-{number}"
            run.mkdir()
            contract = run / "contract.json"
            contract.write_text(json.dumps({"run_id": run.name, "repos": ["api"],
                                            "repo_paths": {"api": str(self.repo)},
                                            "autonomy": {"review_fix_limit": limit}}))
            history = run / "state.json"
            history.write_text("{}")
            source = {"run_id": run.name, "contract_path": str(contract),
                      "contract_sha256": workflow.sha(contract), "state_path": str(history),
                      "state_sha256": workflow.sha(history), "used_passes": used}
            sources.append(source)
            audits[str(contract)] = {"run_id": run.name, "state_path": str(history),
                                     "state_sha256": workflow.sha(history), "review_fix_count": used,
                                     "grants": [], "granted_additional_passes": 0}
        decision = {"repo": "api", "work_item": "work-1", "approved_by": "user",
                    "user_authorization": "Reconcile four used passes", "approval_question": "Reconcile?",
                    "approved_at": "2026-01-01T00:00:00Z", "reason": "Reconcile histories",
                    "additional_passes": 1, "used_passes": 4, "effective_limit": 9,
                    "recovery_sources": sources}
        decision_path = self.save("recovery.json", decision)
        self.c["budget_continuity"] = [{**decision, "decision_path": decision_path,
                                        "decision_sha256": workflow.sha(decision_path)}]
        with patch.object(workflow, "validate_history", side_effect=lambda path, repo, **kw: audits[str(path)]):
            self.assertEqual(4, workflow.review_budget([], self.contract, self.c, "api")[0])
            self.c["autonomy"]["review_fix_limit"] = 2
            self.assertEqual(0, workflow.review_budget([], self.contract, self.c, "api")[0])

    def test_gate_limit_counts_predecessor_attempts(self):
        self.c["budget_work_items"] = {"api": "work-1"}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        self.record_gate_fix()
        predecessor = self.contract
        self.new_budget_run("successor", predecessor=predecessor)
        self.enable_autonomy()
        self.ready()
        self.implement()
        self.record_gate_fix()
        self.record_gate_fix()
        budget = workflow.validate_history(self.contract, "api")["gate_fix_budget"]
        self.assertEqual((3, 1, 2, 0), (budget["limit"], budget["historical_used_attempts"],
                                      budget["current_used_attempts"], budget["remaining_attempts"]))

    def test_explicit_grant_extends_authorized_limit_only_after_exhaustion(self):
        self.enable_autonomy()
        self.c["autonomy"]["review_fix_limit"] = 1
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        review_path = self.review()
        self.move("reviewed", review_path=review_path)

        def grant(name):
            previous_path = workflow.history(self.run / "api")[-1][1]
            return self.save(name, self.artifact(workflow="fix", contract_sha256=workflow.sha(self.contract),
                additional_passes=1, purpose="plan-gap", reason="Finish the plan gap", approved_by="user",
                user_authorization="Grant one pass", approval_question="Grant one pass?",
                approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous_path),
                previous_state_sha256=workflow.sha(previous_path), review_path=review_path,
                review_sha256=workflow.sha(review_path), review_round=1, finding_ids=[], criterion_ids=["fix.ac-1"]))

        with self.assertRaisesRegex(ValueError, "not exhausted"):
            self.move("reviewed", budget_grant_path=grant("early-grant.json"))
        self.source.write_text("first repair\n")
        self.move("edited-unverified", action="plan-gap")
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        review_path = self.review()
        self.move("reviewed", review_path=review_path)
        previous_path, previous = workflow.history(self.run / "api")[-1][1:]
        request = self.save("grant.json", self.artifact(workflow="fix", contract_sha256=workflow.sha(self.contract),
            additional_passes=1, purpose="plan-gap", reason="Finish the plan gap", approved_by="user",
            user_authorization="Grant one pass", approval_question="Grant one pass?",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous_path),
            previous_state_sha256=workflow.sha(previous_path), review_path=review_path,
            review_sha256=workflow.sha(review_path), review_round=previous["latest_review_round"],
            finding_ids=[], criterion_ids=["fix.ac-1"]))
        self.move("reviewed", budget_grant_path=request)
        self.assertEqual(2, workflow.validate_history(self.contract, "api")["review_fix_limit"])


class AutonomousSliceBudgetTests(SliceLifecycleFixture, unittest.TestCase):
    def test_slice_gets_five_authorized_passes(self):
        self.c["autonomy"] = authorization()
        self.save("contract.json", self.c)
        touched = ["a.txt"]
        (self.repo / "a.txt").write_text("a1\n")
        first = self.move_slice("a", "implemented", touched, author_agent_id="author-a", matrix_path=self.slice_matrix("a"))
        self.assertEqual(5, first["review_fix_limit"])
        self.assertEqual(5, workflow.audit_slice_history(self.contract, "api", "a", strict=True)["review_fix_limit"])

    def test_slice_five_repairs_are_charged_and_sixth_is_refused(self):
        self.c["autonomy"] = authorization()
        self.save("contract.json", self.c)
        self.accept("a", "a.txt")
        touched = ["a.txt"]
        self.move_slice("a", "edited-unverified", touched, action="integration-fix", author_agent_id="author-a")
        self.move_slice("a", "pre-review-passed", touched,
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(touched))])
        finding = {"id": "api-1", "file": "a.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong", "recommendation": "fix",
                   "failure_scenario": "x", "verification_expectation": "inspect", "criterion_ids": [],
                   "verification_kind": "static"}
        round_number = 2
        for number in range(5):
            finding["status"] = "new" if number == 0 else "recurring"
            self.move_slice("a", "needs-fix", touched,
                            review_path=self.slice_review("a", touched, round_number, [finding]))
            applied = self.save(f"applied-{number}.json", self.artifact(round=round_number, applied=[],
                                failed=[{"id": "api-1", "reason": "not yet verified"}], skipped=[]))
            self.move_slice("a", "edited-unverified", touched, action="review-fix", applied_path=applied)
            self.move_slice("a", "pre-review-passed", touched,
                            pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(touched))])
            round_number += 1
        finding["status"] = "recurring"
        self.move_slice("a", "needs-fix", touched, review_path=self.slice_review("a", touched, round_number, [finding]))
        applied = self.save("applied-last.json", self.artifact(round=round_number, applied=[],
                            failed=[{"id": "api-1", "reason": "not yet verified"}], skipped=[]))
        with self.assertRaisesRegex(ValueError, "Slice review-fix budget exhausted"):
            self.move_slice("a", "edited-unverified", touched, action="review-fix", applied_path=applied)
        audit = workflow.audit_slice_history(self.contract, "api", "a", strict=True)
        self.assertEqual((5, 5), (audit["review_fix_count"], audit["review_fix_limit"]))


if __name__ == "__main__":
    unittest.main()
