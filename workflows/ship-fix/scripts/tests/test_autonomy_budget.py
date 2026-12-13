"""Exercise pre-authorized budgets through real lifecycle transitions."""

import unittest
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from autonomy_budget_fixtures import RepositoryBudgetFixture, authorization
from lifecycle_context import workflow
from slice_fixtures import SliceLifecycleFixture




class AutonomousRepositoryBudgetTests(RepositoryBudgetFixture, unittest.TestCase):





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
