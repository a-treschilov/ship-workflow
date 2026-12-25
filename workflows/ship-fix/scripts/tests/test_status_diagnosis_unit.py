"""Exercise the read-only projection of controller and bootstrap status."""

import importlib.util
from pathlib import Path
from datetime import datetime, timezone
import unittest
from unittest.mock import Mock, patch


path = Path(__file__).resolve().parents[2] / "lib" / "status_diagnosis.py"
spec = importlib.util.spec_from_file_location("status_diagnosis_subject", path)
diagnosis = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diagnosis)


class StatusDiagnosisTests(unittest.TestCase):
    def test_retired_slice_author_exposes_diagnostic_and_budget(self):
        evidence = {"retirement": "/run/retired.json", "supporting": ["/run/retired.json", "/run/stderr"]}
        result = {"status": "blocked", "stage": "slice-implement", "repo": "api", "slice_id": "a",
                  "phase_id": "author-1", "reason": "Slice implementation technical retries exhausted",
                  "failure": "pre-intent", "diagnostic_path": "/run/stderr", "evidence_paths": evidence,
                  "technical_retries_used": 2, "technical_retries_limit": 2}
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual(("slice-implement", "api", "a", "author-1"),
                         tuple(diagnostic[key] for key in ("stage", "repo", "slice_id", "operation")))
        self.assertEqual("/run/stderr", diagnostic["evidence"]["diagnostic_path"])
        self.assertEqual(evidence, diagnostic["evidence"]["evidence_paths"])
        self.assertEqual({"used": 2, "limit": 2, "remaining": 0}, diagnostic["budgets"]["technical_retries"])
        self.assertEqual("inspect-evidence", diagnostic["next_action"])

    def test_scoped_authorization_reference_is_available_in_diagnosis(self):
        result = {"status": "blocked", "stage": "slice-check-attribution", "repo": "api",
                  "authorization_path": "/run/authorization.json", "authorization_sha256": "a" * 64}
        evidence = diagnosis.attach(result)["diagnosis"]["evidence"]
        self.assertEqual(result["authorization_path"], evidence["authorization_path"])
        self.assertEqual(result["authorization_sha256"], evidence["authorization_sha256"])

    def test_uncertain_authorization_requires_evidence_inspection(self):
        result = {"status": "uncertain", "stage": "slice-check-attribution", "reconciliation_required": True,
                  "authorization_path": "/run/authorization.json", "reason": "Publication outcome is uncertain"}
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertEqual(result["authorization_path"], diagnostic["evidence"]["authorization_path"])

    def test_reconciliation_requires_inspection_unless_work_is_unconfirmed(self):
        result = {"status": "uncertain", "reconciliation_required": True,
                  "unresolved_operations": [{"operation": "bootstrap-1", "error": "missing"}]}
        self.assertEqual("inspect-evidence", diagnosis.attach(result)["diagnosis"]["next_action"])
        result["unresolved_operations"].append({"operation": "bootstrap-2", "error": "Worker outcome is unconfirmed"})
        self.assertEqual("observe", diagnosis.attach(result)["diagnosis"]["next_action"])
        result["unresolved_operations"].pop()
        result["unresolved_operations"].append({"operation": "bootstrap-2", "observation": {
            "status": "failed", "process": {"status": "running"}}})
        self.assertEqual("observe", diagnosis.attach(result)["diagnosis"]["next_action"])
        result["unresolved_operations"].pop()
        result["unresolved_operations"].append({"operation": "bootstrap-2", "observation": {
            "status": "uncertain", "process": {"status": "unconfirmed"}}})
        self.assertEqual("observe", diagnosis.attach(result)["diagnosis"]["next_action"])

    def test_running_controller_keeps_outer_reconciliation_evidence(self):
        unresolved = [{"operation": "bootstrap-3", "error": "unverified"}]
        result = {"status": "running", "unresolved_operations": unresolved,
                  "last_result": {"stage": "gates", "repo": "api"}}
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertEqual(unresolved, diagnostic["evidence"]["unresolved_operations"])

    def test_deadline_is_loaded_from_original_scheduler_binding(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {"deadline_seconds": 3600}}
        workflow.guarded_exists.side_effect = lambda path, _: Path(path).name == "scheduler-start.json"
        journal.autonomous_deadline.return_value = datetime(2000, 1, 1, tzinfo=timezone.utc)
        workflow.review_budget_status.return_value = {"status": "unavailable"}
        stopped = {"status": "stopped", "repo": "api", "contract_path": "/run/contract.json"}
        diagnostic = diagnosis.attach_budget(stopped, stopped["contract_path"], workflow, journal, runtime)["diagnosis"]
        self.assertTrue(diagnostic["deadline_expired"])
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertEqual("2000-01-01T00:00:00+00:00", diagnostic["deadline_at"])
        journal.autonomous_deadline.assert_called_with("/run/contract.json")

    def test_missing_deadline_binding_does_not_suggest_resume(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {"deadline_seconds": 3600}}
        workflow.guarded_exists.side_effect = lambda path, _: Path(path).name == "supervisor-config.json"
        result = {"status": "stopped", "contract_path": "/run/contract.json"}
        diagnostic = diagnosis.attach_budget(result, result["contract_path"], workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertIn("deadline binding is missing", diagnostic["deadline_audit_error"])
        journal.autonomous_deadline.assert_not_called()

    def test_deadline_audit_failure_does_not_hide_available_repair_budget(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {"deadline_seconds": 3600}}
        workflow.guarded_exists.side_effect = lambda path, _: Path(path).name == "supervisor-config.json"
        workflow.review_budget_status.return_value = {"status": "valid", "used_passes": 1, "limit": 4,
                                                       "remaining_passes": 3}
        result = {"status": "stopped", "repo": "api", "contract_path": "/run/contract.json"}
        diagnostic = diagnosis.attach_budget(result, result["contract_path"], workflow, journal, runtime)["diagnosis"]
        self.assertIn("deadline binding is missing", diagnostic["deadline_audit_error"])
        self.assertEqual(3, diagnostic["budgets"]["review_fix"]["remaining"])
        self.assertEqual("inspect-evidence", diagnostic["next_action"])

    def test_unstarted_run_uses_original_run_time_for_its_deadline(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"run_id": "run", "workflow": "fix", "repos": ["api"],
                                          "autonomy": {"deadline_seconds": 3600, "approved_at": "2000-01-01T00:00:00Z"}}
        workflow.guarded_exists.return_value = False
        journal.read.return_value = ({"schema_version": 2, "run_id": "run", "workflow": "fix", "repos": ["api"],
                                      "started_at": "2000-01-01T00:00:00Z", "description": "Fix the issue"}, "hash")
        journal.parse_deadline.return_value = datetime(2000, 1, 1, tzinfo=timezone.utc)
        result = {"status": "not-started", "contract_path": "/run/contract.json"}
        diagnostic = diagnosis.attach_budget(result, result["contract_path"], workflow, journal, runtime)["diagnosis"]
        self.assertEqual("run-metadata", diagnostic["deadline_source"])
        self.assertEqual("2000-01-01T01:00:00+00:00", diagnostic["deadline_at"])
        self.assertEqual("inspect-evidence", diagnostic["next_action"])

    def test_deadline_binding_error_preserves_active_and_completed_status(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {"deadline_seconds": 3600}}
        workflow.guarded_exists.return_value = True
        journal.autonomous_deadline.side_effect = AttributeError("invalid started_at")
        for status, action in (("running", "observe"), ("completed", "none"), ("stopped", "inspect-evidence")):
            with self.subTest(status=status):
                result = {"status": status, "contract_path": "/run/contract.json"}
                diagnostic = diagnosis.attach_budget(result, result["contract_path"], workflow, journal, runtime)["diagnosis"]
                self.assertEqual(action, diagnostic["next_action"])
                self.assertIn("invalid started_at", diagnostic["deadline_audit_error"])

    def test_distinct_earlier_observation_does_not_mislabel_bound_deadline(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {"deadline_seconds": 3600}}
        workflow.guarded_exists.return_value = True
        journal.autonomous_deadline.return_value = datetime(2999, 1, 1, tzinfo=timezone.utc)
        result = {"status": "stopped", "contract_path": "/run/contract.json", "last_result": {
                  "deadline_at": "2000-01-01T00:00:00Z"}}
        diagnostic = diagnosis.attach_budget(result, result["contract_path"], workflow, journal, runtime)["diagnosis"]
        self.assertEqual("2999-01-01T00:00:00+00:00", diagnostic["deadline_at"])
        self.assertEqual("2000-01-01T00:00:00Z", diagnostic["earliest_deadline_at"])
        self.assertTrue(diagnostic["deadline_disagreement"])
        self.assertEqual("inspect-evidence", diagnostic["next_action"])

    def test_unstarted_run_rejects_incomplete_metadata(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"run_id": "run", "workflow": "fix", "repos": ["api"],
                                          "autonomy": {"deadline_seconds": 3600}}
        workflow.guarded_exists.return_value = False
        journal.read.return_value = ({"schema_version": 2, "run_id": "run", "workflow": "fix", "repos": ["api"],
                                      "started_at": "2026-01-01T00:00:00Z"}, "hash")
        result = {"status": "not-started", "contract_path": "/run/contract.json"}
        diagnostic = diagnosis.attach_budget(result, result["contract_path"], workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertIn("Run metadata does not match", diagnostic["deadline_audit_error"])

    def test_expired_or_invalid_deadline_never_suggests_new_work(self):
        for deadline in ("2000-01-01T00:00:00Z", "invalid", "2000-01-01T00:00:00", "", 0, False, None):
            for status in ("stopped", "interrupted", "not-started", "blocked"):
                result = {"status": status, "contract_path": "/run/contract.json", "deadline_at": deadline}
                with self.subTest(deadline=deadline, status=status):
                    diagnostic = diagnosis.attach(result)["diagnosis"]
                    self.assertEqual("inspect-evidence", diagnostic["next_action"])
                    self.assertTrue(diagnostic.get("deadline_expired") or diagnostic.get("deadline_error"))
        active = diagnosis.attach({"status": "running", "deadline_at": "2000-01-01T00:00:00Z"})["diagnosis"]
        self.assertEqual("observe", active["next_action"])
        self.assertTrue(active["deadline_expired"])
        future = diagnosis.attach({"status": "stopped", "deadline_at": "2999-01-01T00:00:00Z"})["diagnosis"]
        self.assertEqual("resume", future["next_action"])
        self.assertFalse(future["deadline_expired"])

    def test_intermediate_or_earlier_deadline_is_not_hidden(self):
        result = {"status": "stopped", "deadline_at": "2999-01-01T00:00:00Z", "last_result": {
                  "status": "blocked", "deadline_at": "2000-01-01T00:00:00Z", "last_result": {"stage": "gates"}}}
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertEqual("2000-01-01T00:00:00Z", diagnostic["deadline_at"])
        self.assertEqual(2, len(diagnostic["deadline_observations"]))
        result["last_result"]["deadline_at"] = ""
        self.assertIn("deadline_error", diagnosis.attach(result)["diagnosis"])

    def test_recovery_hint_cannot_override_expired_deadline(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {"recovery_retries": 1}}
        workflow.review_budget_status.return_value = {"status": "unavailable"}
        ledger, spec = Mock(), Mock()
        ledger.history.return_value = []
        result = {"status": "blocked", "repo": "api", "blocker": "probe",
                  "deadline_at": "2000-01-01T00:00:00Z"}
        with patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
             patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
            diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertEqual({"used": 0, "limit": 1, "remaining": 1}, diagnostic["budgets"]["recovery_retries"])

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

    def test_unavailable_budget_does_not_offer_new_work(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {"recovery_retries": 1}}
        ledger, spec = Mock(), Mock()
        ledger.history.return_value = []
        valid = {"status": "valid", "used_passes": 1, "limit": 2, "remaining_passes": 1}
        for unavailable_slice in (False, True):
            for status, action in (("blocked", "inspect-evidence"), ("stopped", "inspect-evidence"),
                                   ("running", "observe"), ("completed", "none")):
                workflow.review_budget_status.side_effect = ([valid, {"status": "unavailable"}] if unavailable_slice
                                                              else [{"status": "unavailable"}])
                result = {"status": status, "repo": "api", "slice_id": "part", "blocker": "probe"}
                with self.subTest(unavailable_slice=unavailable_slice, status=status), \
                     patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
                     patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
                    diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
                    self.assertEqual(action, diagnostic["next_action"])
                    self.assertIn("budget audit is unavailable", diagnostic["budget_error"])
                    self.assertEqual(1, diagnostic["budgets"]["recovery_retries"]["remaining"])
                    if unavailable_slice:
                        self.assertEqual(1, diagnostic["budgets"]["review_fix"]["remaining"])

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

    def test_pending_recovery_for_other_blocker_prevents_new_recovery_hint(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {"recovery_retries": 3}}
        workflow.review_budget_status.return_value = {"status": "valid", "used_passes": 0, "limit": 2,
                                                       "remaining_passes": 2}
        ledger, spec = Mock(), Mock()
        task = {"state_sha256": "sha", "phase_id": "phase", "check_id": "check"}
        ledger.history.return_value = [({"blocker": "earlier", "reason": "fixed"}, Path("/run/pending.json"),
                                        "sha", None, None, task)]
        ledger.probe.identifier.return_value = "after-1"
        journal.inspect.return_value = {"status": "absent"}
        result = {"status": "blocked", "repo": "api", "blocker": "current"}
        with patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
             patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
            diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertEqual("earlier", diagnostic["evidence"]["pending_recovery"]["blocker"])
        self.assertEqual("/run/pending.json", diagnostic["evidence"]["pending_recovery"]["path"])
        journal.inspect.return_value = {"status": "running"}
        with patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
             patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
            diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertEqual("after-1", diagnostic["evidence"]["pending_recovery"]["operation"])
        interrupted = {"status": "interrupted", "repo": "api"}
        with patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
             patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
            diagnostic = diagnosis.attach_budget(interrupted, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        journal.inspect.return_value = {"status": "absent"}
        with patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
             patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
            diagnostic = diagnosis.attach_budget(interrupted, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        for observed, action in (({"status": "uncertain", "process": {"status": "unconfirmed"}}, "observe"),
                                 ({"status": "uncertain", "process": {"status": "exited"}}, "inspect-evidence")):
            journal.inspect.return_value = observed
            with self.subTest(observed=observed), \
                 patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
                 patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
                diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
            self.assertEqual(action, diagnostic["next_action"])
        ledger.history.return_value[0][0]["blocker"] = "current"
        for observed, action in (({"status": "running"}, "observe"),
                                 ({"status": "uncertain", "process": {"status": "unconfirmed"}}, "observe"),
                                 ({"status": "absent"}, "recover")):
            journal.inspect.return_value = observed
            with self.subTest(same_blocker=observed), \
                 patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
                 patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
                diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
            self.assertEqual(action, diagnostic["next_action"])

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
