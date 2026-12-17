"""Exercise the read-only projection of controller and bootstrap status."""

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock, patch


path = Path(__file__).resolve().parents[2] / "lib" / "status_diagnosis.py"
spec = importlib.util.spec_from_file_location("status_diagnosis_subject", path)
diagnosis = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diagnosis)


class StatusDiagnosisTests(unittest.TestCase):
    def test_running_dependency_reports_the_live_probe_operation(self):
        result = {"status": "running", "last_result": {"stage": "gates", "phase_id": "failed-check",
                  "dependency_observation": {"status": "running", "operation": "dependency-probe"}}}
        diagnostic = diagnosis.describe(result)
        self.assertEqual("dependency-probe", diagnostic["operation"])
        self.assertEqual("running", diagnostic["operation_status"])
        self.assertEqual("observe", diagnostic["next_action"])

    def test_running_status_preserves_last_observation_and_budget(self):
        record = {"status": "running", "last_result": {"stage": "pre-review", "repo": "api",
                  "phase_id": "check-1", "reason": "waiting", "observation": {"status": "running"},
                  "technical_retries_used": 2, "technical_retries_limit": 3,
                  "evidence_paths": {"check": "/run/check.json"}}}
        result = diagnosis.attach(record)
        self.assertEqual("observe", result["diagnosis"]["next_action"])
        self.assertEqual("running", result["diagnosis"]["operation_status"])
        self.assertEqual({"used": 2, "limit": 3, "remaining": 1},
                         result["diagnosis"]["budgets"]["technical_retries"])
        self.assertEqual(record["last_result"]["evidence_paths"], result["diagnosis"]["evidence"]["evidence_paths"])
        self.assertEqual(record["last_result"], result["last_result"])

    def test_blocker_requires_inspection_and_bootstrap_interruption_repeats_auto(self):
        self.assertEqual("inspect-evidence", diagnosis.describe({"status": "blocked"})["next_action"])
        self.assertEqual("repeat-auto", diagnosis.describe({"status": "interrupted", "bootstrap_dir": "/run"})["next_action"])
        self.assertEqual("resume", diagnosis.describe({"status": "interrupted", "contract_path": "/run/contract.json"})["next_action"])

    def test_audited_repo_and_slice_budgets_are_reported_with_reservations(self):
        repo_budget = {"status": "valid", "used_passes": 2, "limit": 4, "remaining_passes": 1,
                       "reserved_passes": 1, "historical_used_passes": 3, "state_path": "/run/api/state.json",
                       "source_matches_state": True, "gate_fix_budget": {"cumulative_used_attempts": 2,
                       "limit": 3, "remaining_attempts": 1}}
        slice_budget = {"status": "valid", "used_passes": 1, "limit": 5, "remaining_passes": 4}
        workflow = Mock()
        workflow.review_budget_status.side_effect = [repo_budget, slice_budget]
        result = diagnosis.attach_budget({"status": "blocked", "repo": "api", "slice_id": "part"},
                                         "/run/contract.json", workflow)["diagnosis"]
        self.assertEqual({"used": 2, "limit": 4, "remaining": 1, "reserved": 1, "historical_used": 3},
                         result["budgets"]["review_fix"])
        self.assertEqual({"used": 2, "limit": 3, "remaining": 1}, result["budgets"]["gate_fix"])
        self.assertEqual(4, result["budgets"]["slice_review_fix"]["remaining"])
        workflow.review_budget_status.assert_any_call("/run/contract.json", "api", slice_id="part")

    def test_current_operation_inspection_keeps_prior_observation(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        journal.inspect.return_value = {"status": "running"}
        result = {"status": "blocked", "last_result": {"phase_id": "review-1",
                  "observation": {"status": "uncertain"}}}
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("running", diagnostic["operation_status"])
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertEqual({"status": "uncertain"}, diagnostic["observation"])
        self.assertEqual({"status": "running"}, diagnostic["current_operation"])

    def test_running_or_uncertain_operation_takes_precedence_over_recovery_hint(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {"recovery_retries": 2}}
        workflow.review_budget_status.return_value = {"status": "unavailable"}
        spec = Mock()
        ledger = Mock()
        result = {"status": "blocked", "repo": "api", "phase_id": "check-1", "blocker": {"reason": "service"}}
        for observed in ({"status": "running"}, {"status": "uncertain", "process": {"status": "unconfirmed"}}):
            for entries in ([], [({"blocker": result["blocker"]}, None, None, {"status": "available"})]):
                journal.inspect.return_value = observed
                ledger.history.return_value = entries
                with self.subTest(observed=observed, entries=entries), \
                     patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
                     patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
                    diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
                self.assertEqual("observe", diagnostic["next_action"])

    def test_inaccessible_operation_does_not_offer_recovery(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {"recovery_retries": 1}}
        workflow.review_budget_status.return_value = {"status": "unavailable"}
        journal.inspect.side_effect = OSError("operation records unavailable")
        spec, ledger = Mock(), Mock()
        ledger.history.return_value = []
        result = {"status": "blocked", "repo": "api", "phase_id": "check-1", "blocker": {"reason": "service"}}
        with patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
             patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
            diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertIn("operation records unavailable", diagnostic["operation_error"])
        stopped = {**result, "status": "stopped", "contract_path": "/run/contract.json"}
        with patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
             patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
            diagnostic = diagnosis.attach_budget(stopped, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])

    def test_running_controller_retains_diagnosis_through_stopped_result(self):
        result = {"status": "running", "last_result": {"status": "stopped", "last_result": {
                  "status": "blocked", "stage": "review", "repo": "api", "phase_id": "review-1",
                  "reason": "service unavailable"}}}
        diagnostic = diagnosis.describe(result)
        self.assertEqual(("review", "api", "review-1", "service unavailable"),
                         (diagnostic["stage"], diagnostic["repo"], diagnostic["operation"], diagnostic["reason"]))
        self.assertEqual("observe", diagnostic["next_action"])


if __name__ == "__main__":
    unittest.main()
