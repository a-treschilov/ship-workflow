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

    def test_excluded_recovery_ledger_is_not_loaded_for_status(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {"recovery_retries": 1}}
        runtime.guard.side_effect = ValueError("read_excludes")
        result = {"status": "blocked", "repo": "api", "blocker": "probe"}
        with patch.object(diagnosis.importlib.util, "spec_from_file_location") as load:
            diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        load.assert_not_called()
        self.assertIn("read_excludes", diagnostic["budget_error"])
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        stopped = {**result, "status": "stopped", "contract_path": "/run/contract.json"}
        diagnostic = diagnosis.attach_budget(stopped, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        running = {**result, "status": "running"}
        diagnostic = diagnosis.attach_budget(running, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        completed = {**result, "status": "completed"}
        diagnostic = diagnosis.attach_budget(completed, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("none", diagnostic["next_action"])
        no_repo = {"status": "stopped", "contract_path": "/run/contract.json"}
        diagnostic = diagnosis.attach_budget(no_repo, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertIn("read_excludes", diagnostic["budget_error"])
        self.assertEqual("inspect-evidence", diagnostic["next_action"])

    def test_excluded_scenario_adapter_is_guarded_before_import(self):
        source = path.with_name("recovery_probe.py")
        spec = importlib.util.spec_from_file_location("status_recovery_probe_subject", source)
        probe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe)
        runtime = Mock()
        runtime.guard.side_effect = ValueError("read_excludes")
        with patch.object(probe.importlib.util, "spec_from_file_location") as load:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                probe.scenario_adapter(contract="/run/contract.json", value={}, workflow=Mock(), runtime=runtime)
        load.assert_not_called()
        self.assertEqual("scenario_recovery_probe.py", runtime.guard.call_args.args[1][0].name)
        runtime.guard.side_effect = None
        workflow = Mock()
        workflow.guard_path.side_effect = ValueError("inherited read_excludes")
        with patch.object(probe.importlib.util, "spec_from_file_location") as load:
            with self.assertRaisesRegex(ValueError, "inherited read_excludes"):
                probe.scenario_adapter(contract="/run/contract.json", value={}, workflow=workflow, runtime=runtime)
        load.assert_not_called()

    def test_scenario_module_uses_inherited_context_without_reloading_workflow(self):
        source = path.with_name("scenario_recovery_probe.py")
        spec = importlib.util.spec_from_file_location("status_scenario_adapter_subject", source)
        adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adapter)
        workflow, journal, runtime = Mock(), Mock(), Mock()
        with patch.object(adapter.importlib.util, "spec_from_file_location",
                          wraps=importlib.util.spec_from_file_location) as loaded:
            module = adapter.scenario_module(contract="/run/contract.json", value={}, workflow=workflow, journal=journal,
                                             runtime=runtime)
        self.assertIs(module.workflow, workflow)
        self.assertIs(module.runtime.state, runtime.state)
        module.runtime.guard("/run/contract.json", [Path("/run/evidence")])
        workflow.guard_path.assert_any_call(Path("/run/evidence"), {})
        self.assertNotIn("autonomous_gates.py", [Path(call.args[1]).name for call in loaded.call_args_list])
        workflow.guard_path.side_effect = ValueError("read_excludes")
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            module.journal.autonomous_deadline("/run/contract.json")
        journal.autonomous_deadline.assert_not_called()
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            module.runtime.guard("/run/contract.json", [Path("/run/operations/prior-scenario-task.json")])
        with patch.object(adapter.importlib.util, "spec_from_file_location") as loaded:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                adapter.scenario_module(contract="/run/contract.json", value={}, workflow=workflow, journal=journal,
                                        runtime=runtime)
        loaded.assert_not_called()

    def test_scenario_recovery_guards_tasks_with_inherited_policy(self):
        source = path.with_name("recovery_probe.py")
        spec = importlib.util.spec_from_file_location("status_recovery_context_subject", source)
        probe = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe)
        workflow, journal, runtime = Mock(), Mock(), Mock()
        workflow.guard_path.side_effect = ValueError("inherited read_excludes")
        with self.assertRaisesRegex(ValueError, "inherited read_excludes"):
            probe.preflight("/run/contract.json", "probe", [], "/project", None, [], None,
                            context=(workflow, journal, runtime, {}))
        journal.read.assert_not_called()
        source = path.with_name("scenario_recovery_probe.py")
        spec = importlib.util.spec_from_file_location("status_scenario_context_subject", source)
        adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adapter)
        value = {"acceptance": {"scenario_probes": {"api": {"recovery_probe": {}}}}}
        with self.assertRaisesRegex(ValueError, "inherited read_excludes"):
            adapter.declaration(Path("/run/contract.json"), value, "api", Path("/run/api/state.json"),
                                "auto-scenario-" + "a" * 64, "scenario.probe", workflow=workflow,
                                journal=journal, runtime=runtime)
        journal.read.assert_not_called()

    def test_recovery_history_guards_requests_before_journal_read(self):
        source = path.with_name("recovery_ledger.py")
        spec = importlib.util.spec_from_file_location("status_recovery_ledger_subject", source)
        ledger = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ledger)
        workflow, journal, runtime = Mock(), Mock(), Mock()
        workflow.guarded_exists.return_value = True
        workflow.guarded_names.return_value = ["same-run-recovery-1-request.json"]
        workflow.guard_path.side_effect = ValueError("inherited read_excludes")
        with self.assertRaisesRegex(ValueError, "inherited read_excludes"):
            ledger.history(Path("/run/contract.json"), {"autonomy": {"recovery_retries": 1}},
                           workflow=workflow, journal=journal, runtime=runtime)
        journal.read.assert_not_called()

    def test_scenario_retry_guards_ledger_before_import(self):
        source = path.with_name("autonomous_scenario_operation.py")
        spec = importlib.util.spec_from_file_location("status_scenario_operation_subject", source)
        operation = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(operation)
        workflow, runtime = Mock(), Mock()
        workflow.guarded_exists.return_value = False
        workflow.guard_path.side_effect = ValueError("read_excludes")
        saved = {"attempt": 1, "repo": "api", "boundary": "before"}
        prior = {"id": "prior", "states": {"api": {"state_sha256": "a" * 64}}}
        with patch.object(operation, "workflow", workflow), patch.object(operation, "runtime", runtime), \
             patch.object(operation, "task", return_value=prior), patch.object(operation, "load") as load:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                operation.prior_retirements(Path("/project"), Path("/run/contract.json"),
                    {"autonomy": {"technical_retries": 1}}, saved, deadline=object())
        load.assert_not_called()
        self.assertEqual("recovery_ledger.py", workflow.guard_path.call_args.args[0].name)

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
