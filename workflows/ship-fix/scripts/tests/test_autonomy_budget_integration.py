"""Repository budget integration with contracts, files and historical bindings."""

from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import patch

from autonomy_budget_fixtures import RepositoryBudgetFixture
from lifecycle_context import workflow


class RepositoryBudgetIntegrationTests(RepositoryBudgetFixture, unittest.TestCase):
    def test_contract_requires_explicit_complete_authorization(self):
        self.enable_autonomy()
        workflow.contract(self.contract)
        original_policy = self.c.get("telemetry_policy")
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_implementation_required": "yes"}
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "agent_implementation_required must be boolean"):
            workflow.contract(self.contract)
        if original_policy is None:
            del self.c["telemetry_policy"]
        else:
            self.c["telemetry_policy"] = original_policy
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
