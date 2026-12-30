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
    def test_missing_host_blocker_preserves_selected_operation_and_path(self):
        supervisor_spec = importlib.util.spec_from_file_location("host_blocker_subject", path.with_name("autonomous_supervisor.py"))
        supervisor = importlib.util.module_from_spec(supervisor_spec)
        supervisor_spec.loader.exec_module(supervisor)
        error = FileNotFoundError(2, "Selected host executable is missing or not executable", "/project/codex")
        error.phase_id, error.repo, error.phase = "author-1", "api", "implement"
        result = diagnosis.attach(supervisor.missing_host_blocker(error))["diagnosis"]
        self.assertEqual(("agent-dispatch", "api", "author-1"),
                         (result["stage"], result["repo"], result["operation"]))
        self.assertEqual({"executable": "/project/codex", "condition": "missing-or-not-executable", "phase": "implement"},
                         result["evidence"]["diagnostic"])
        self.assertEqual("inspect-evidence", result["next_action"])
        error.slice_id = "slice-a"
        result = diagnosis.attach(supervisor.missing_host_blocker(error))["diagnosis"]
        self.assertEqual(("agent-dispatch", "slice-a"), (result["stage"], result["slice_id"]))

    def test_failed_check_author_exhaustion_preserves_scope_budget_and_evidence(self):
        record = {"status": "blocked", "stage": "slice-check-repair", "repo": "api", "slice_id": "a",
                  "phase_id": "author-2", "reason": "Failed-check technical retry budget exhausted",
                  "failure": "pre-intent", "diagnostic_path": "/run/worker-stderr",
                  "evidence_paths": {"retirement": "/run/retired.json", "supporting": ["/run/retired.json"]},
                  "technical_retries_used": 2, "technical_retries_limit": 2, "next_action": "inspect-evidence"}
        observed = diagnosis.attach(record)["diagnosis"]
        self.assertEqual(("slice-check-repair", "api", "a", "author-2"),
                         tuple(observed[key] for key in ("stage", "repo", "slice_id", "operation")))
        self.assertEqual({"used": 2, "limit": 2, "remaining": 0}, observed["budgets"]["technical_retries"])
        self.assertEqual("/run/worker-stderr", observed["evidence"]["diagnostic_path"])
        self.assertEqual("inspect-evidence", observed["next_action"])

    def test_stopped_attribution_never_recommends_unbound_resume(self):
        prior = {"status": "running", "stage": "slice-check-attribution", "phase_id": "attribution",
                 "observation_only": True, "observation": {"status": "running"}}
        result = diagnosis.attach({"status": "stopped", "last_result": prior})
        self.assertEqual("observe", result["diagnosis"]["next_action"])
        result["diagnosis"].pop("active_operations", None)
        result["diagnosis"]["next_action"] = "resume"
        self.assertEqual("inspect-evidence", diagnosis.finalize(result)["diagnosis"]["next_action"])

    def setUp(self):
        # These projection tests use mocked filesystems; real locking is exercised by integration tests.
        def history(contract, value, ledger, workflow, journal, runtime, *, bound, observe=None):
            entries = ledger.history(Path(contract), value, workflow=workflow, journal=journal, runtime=runtime,
                                     verify_binding=bound)
            return entries, observe(entries) if observe else None
        mocked = patch.object(diagnosis, "recovery_history_snapshot", side_effect=history)
        mocked.start()
        self.addCleanup(mocked.stop)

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

    def test_unknown_recovery_budget_retains_audited_lower_bound(self):
        result = {"status": "uncertain", "stage": "recovery", "reason": "Publication requires reconciliation",
                  "reconciliation_required": True, "recovery_retries_used": None,
                  "recovery_retries_used_at_least": 1, "recovery_retries_limit": 3}
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual({"used": None, "used_at_least": 1, "limit": 3, "remaining": None},
                         diagnostic["budgets"]["recovery_retries"])
        self.assertEqual("inspect-evidence", diagnostic["next_action"])

    def test_unavailable_probe_and_unknown_budget_survive_history_audit(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {"recovery_retries": 3}}
        ledger, spec = Mock(), Mock()
        result = {"status": "uncertain", "stage": "recovery-probe", "phase_id": "probe-1",
                  "observation": {"status": "unavailable", "operation": "probe-1", "possibly_live": True},
                  "reconciliation_required": True, "recovery_retries_used": None,
                  "recovery_retries_used_at_least": 2, "recovery_retries_limit": 3}
        self.assertEqual("observe", diagnosis.attach(result)["diagnosis"]["next_action"])
        for observed in ({"status": "absent"}, OSError("operation is inaccessible")):
            journal.inspect.side_effect = observed if isinstance(observed, Exception) else None
            journal.inspect.return_value = observed
            for count in (1, 2):
                ledger.history.return_value = [({"blocker": "other"}, None, None, {"status": "unavailable"})] * count
                with self.subTest(observed=observed, count=count), \
                     patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
                     patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
                    diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
                self.assertEqual("observe", diagnostic["next_action"])
                self.assertEqual({"used": None, "used_at_least": 2, "limit": 3, "remaining": None, "observed": count},
                                 diagnostic["budgets"]["recovery_retries"])
                if count < 2:
                    self.assertIn("lower bound", diagnostic["budget_error"])
        journal.inspect.side_effect = None
        journal.inspect.return_value = {"status": "absent"}
        ledger.history.return_value = []
        for autonomy in ({"recovery_retries": 0}, {}):
            workflow.contract.return_value = {"autonomy": autonomy}
            with self.subTest(autonomy=autonomy), \
                 patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
                 patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
                diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
            self.assertEqual("observe", diagnostic["next_action"])
            self.assertIn("conflicts", diagnostic["budget_error"])
            self.assertIsNone(diagnostic["budgets"]["recovery_retries"]["used"])
        ledger.lock_uncertain.return_value = {"observation": {"status": "unavailable", "possibly_live": True},
                                               "possible_operations": []}
        for autonomy in ({"recovery_retries": 1}, {}):
            workflow.contract.return_value = {"autonomy": autonomy}
            with self.subTest(lock_missing=True, autonomy=autonomy), \
                 patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
                 patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger), \
                 patch.object(diagnosis, "recovery_history_snapshot",
                              side_effect=ValueError("Recovery serialization lock is missing")):
                diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
            self.assertEqual("observe", diagnostic["next_action"])
            self.assertEqual({"used": None, "used_at_least": 2, "limit": 3, "remaining": None},
                             diagnostic["budgets"]["recovery_retries"])
            self.assertIn("conflicts", diagnostic["budget_conflict"])

    def test_exact_recorded_recovery_limit_conflict_is_not_discarded(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        ledger, spec = Mock(), Mock()
        ledger.history.return_value = []
        result = {"status": "blocked", "recovery_retries_used": 1, "recovery_retries_limit": 3}
        for autonomy in ({"recovery_retries": 3}, {"recovery_retries": 1}, {"recovery_retries": 0}, {}):
            workflow.contract.return_value = {"autonomy": autonomy}
            with self.subTest(autonomy=autonomy), \
                 patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
                 patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
                diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
            self.assertEqual(3, diagnostic["budgets"]["recovery_retries"]["limit"])
            self.assertEqual(1, diagnostic["budgets"]["recovery_retries"]["used"])
            self.assertIn("lower bound" if autonomy.get("recovery_retries") == 3 else "limit",
                          diagnostic["budget_error"])

    def test_attribution_preserves_nested_worker_observation(self):
        nested = {"status": "uncertain", "process": {"status": "exited"}}
        observation = {"status": "uncertain", "binding_status": "unverified", "observation": nested}
        result = {"status": "uncertain", "stage": "slice-check-attribution", "repo": "api",
                  "check_stage": "gates", "phase_id": "attribution-1", "observation": observation,
                  "reconciliation_required": True}
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertEqual(observation, diagnostic["evidence"]["observation"])
        self.assertEqual("gates", diagnostic["evidence"]["check_stage"])
        nested["process"]["status"] = "running"
        self.assertEqual("observe", diagnosis.attach(result)["diagnosis"]["next_action"])
        nested["process"]["status"] = "exited"
        observation["process"] = {"status": "running"}
        self.assertEqual("observe", diagnosis.attach(result)["diagnosis"]["next_action"])
        nested["process"]["status"] = "running"
        observation["process"]["status"] = "exited"
        unresolved = {"status": "uncertain", "reconciliation_required": True,
                      "unresolved_operations": [{"operation": "attribution-1", "observation": observation}]}
        self.assertEqual("observe", diagnosis.attach(unresolved)["diagnosis"]["next_action"])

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

    def test_interrupted_controller_observes_recorded_live_operation(self):
        for status in ("interrupted", "stopped", "blocked"):
            with self.subTest(status=status):
                result = {"status": status, "last_result": {"stage": "gates", "repo": "api",
                          "phase_id": "gate-1", "observation": {"status": "running"}}}
                diagnostic = diagnosis.attach(result)["diagnosis"]
                self.assertEqual("observe", diagnostic["next_action"])
                self.assertEqual("gate-1", diagnostic["active_operations"][0]["operation"])
                self.assertEqual({"stage": "gates", "repo": "api", "phase_id": "gate-1"},
                                 diagnostic["active_operations"][0]["scope"])
                result["last_result"].pop("observation")
                result["last_result"]["status"] = "running"
                diagnostic = diagnosis.attach(result)["diagnosis"]
                self.assertEqual("observe", diagnostic["next_action"])
                self.assertEqual(("phase", "gate-1"),
                                 (diagnostic["active_operations"][0]["kind"], diagnostic["active_operations"][0]["operation"]))
                for reason in ("Check worker lock is busy", "Slice check worker lock is busy"):
                    result["last_result"] = {"status": "running", "reason": reason}
                    diagnostic = diagnosis.attach(result)["diagnosis"]
                    self.assertEqual("observe", diagnostic["next_action"])
                    self.assertEqual(reason, diagnostic["active_operations"][0]["reason"])
        result = {"status": "uncertain", "stage": "bootstrap", "phase_id": "bootstrap-1",
                  "reconciliation_required": True, "reason": "Bootstrap worker outcome requires reconciliation"}
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertEqual("bootstrap-1", diagnostic["active_operations"][0]["operation"])
        result["reason"] = "Bootstrap output requires reconciliation: invalid output"
        self.assertEqual("inspect-evidence", diagnosis.attach(result)["diagnosis"]["next_action"])

    def test_conflicting_controller_and_multiple_attempts_keep_active_provenance(self):
        result = {"status": "uncertain", "stage": "bootstrap", "reconciliation_required": True,
                  "unresolved_operations": [{"operation": "bootstrap-1", "observation": {"status": "running"}},
                                            {"operation": "bootstrap-2", "error": "Worker outcome is unconfirmed"}],
                  "controller_observations": [{"operation": "bootstrap-3", "controller": {
                      "status": "uncertain", "last_result": {"status": "running", "stage": "gates",
                                                                    "repo": "api", "phase_id": "gate-1"}}}]}
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        active = diagnostic["active_operations"]
        self.assertEqual({"bootstrap-1", "bootstrap-2"},
                         {item["operation"] for item in active if item["kind"] == "unresolved"})
        controller = next(item for item in active if item.get("bootstrap_operation") == "bootstrap-3")
        self.assertEqual("gate-1", controller["operation"])
        self.assertEqual({"stage": "gates", "repo": "api", "phase_id": "gate-1"}, controller["scope"])
        result["unresolved_operations"] = []
        result["controller_observations"][0]["controller"] = {"status": "uncertain", "phase_id": "gate-1",
            "observation": {"status": "uncertain", "process": {"status": "exited"}}}
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertNotIn("active_operations", diagnostic)

    def test_bootstrap_operation_is_not_inspected_as_controller_operation(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {}}
        result = {"status": "blocked", "stage": "bootstrap", "phase_id": "bootstrap-1",
                  "contract_path": "/run/contract.json", "bootstrap_response": {"status": "blocked"},
                  "controller_observation": {"status": "not-started"}}
        diagnostic = diagnosis.attach_budget(result, result["contract_path"], workflow, journal, runtime)["diagnosis"]
        self.assertEqual("bootstrap", diagnostic["operation_source"])
        self.assertEqual("bootstrap-1", diagnostic["operation"])
        journal.inspect.assert_not_called()
        result.pop("stage")
        diagnostic = diagnosis.attach_budget(result, result["contract_path"], workflow, journal, runtime)["diagnosis"]
        self.assertEqual("bootstrap", diagnostic["operation_source"])
        journal.inspect.assert_not_called()
        result["blocker"] = "probe"
        workflow.contract.return_value = {"autonomy": {"recovery_retries": 1}}
        ledger, spec = Mock(), Mock()
        ledger.history.return_value = []
        with patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
             patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
            diagnostic = diagnosis.attach_budget(result, result["contract_path"], workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        journal.inspect.assert_not_called()

    def test_completed_status_with_live_or_unverified_work_is_not_reported_as_settled(self):
        result = {"status": "completed", "unresolved_operations": [
            {"operation": "other", "observation": {"status": "running"}}]}
        projected = diagnosis.attach_budget(result, None, Mock())
        self.assertEqual(("uncertain", "completed", True),
                         (projected["status"], projected["recorded_status"], projected["reconciliation_required"]))
        self.assertEqual("observe", projected["diagnosis"]["next_action"])
        self.assertEqual("other", projected["diagnosis"]["active_operations"][0]["operation"])
        projected = diagnosis.attach_budget({"status": "completed", "reconciliation_required": True}, None, Mock())
        self.assertEqual(("uncertain", "completed", "inspect-evidence"),
                         (projected["status"], projected["recorded_status"], projected["diagnosis"]["next_action"]))

        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {}}
        workflow.review_budget_status.return_value = {"status": "valid", "used_passes": 0, "limit": 2,
                                                       "remaining_passes": 2}
        runtime.state.controller_binding.current.return_value = {"contract_path": "/run/contract.json",
                                                                  "contract_sha256": "a" * 64}
        result = {"status": "completed", "last_result": {"status": "running", "stage": "gates",
                  "repo": "api", "phase_id": "gate-1"}}
        journal.inspect.return_value = {"status": "finished", "result": {"exit_code": 0}}
        journal.inspect_current.return_value = journal.inspect.return_value
        projected = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)
        self.assertEqual(("completed", "none"), (projected["status"], projected["diagnosis"]["next_action"]))
        self.assertNotIn("completion_conflict", projected["diagnosis"])
        runtime.state.controller_binding.current.return_value = None
        projected = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)
        self.assertEqual(("uncertain", "inspect-evidence"),
                         (projected["status"], projected["diagnosis"]["next_action"]))

    def test_status_cli_retains_controller_operation_after_completion_revalidation(self):
        runner_path = Path(__file__).resolve().parents[1] / "ship_run.py"
        spec = importlib.util.spec_from_file_location("ship_status_completion_test", runner_path)
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        supervisor = Mock()
        supervisor.status.return_value = {"status": "completed", "stage": "gates", "repo": "api",
                                          "phase_id": "gate-1"}
        supervisor.workflow.contract.return_value = {"autonomy": {}}
        supervisor.workflow.review_budget_status.return_value = {"status": "valid", "used_passes": 0,
                                                                 "limit": 2, "remaining_passes": 2}
        supervisor.schedule.completion_status.return_value = {"status": "completed", "certificate_path": "/run/cert"}
        supervisor.journal.inspect.return_value = {"status": "running"}
        supervisor.load.return_value = diagnosis
        with patch.object(runner, "supervisor_module", return_value=supervisor):
            projected = runner.main(["status", "--contract", "/run/contract.json"])
        self.assertEqual(("uncertain", "completed", "observe"),
                         (projected["status"], projected["recorded_status"], projected["diagnosis"]["next_action"]))
        self.assertEqual("gate-1", projected["diagnosis"]["operation"])
        self.assertEqual("/run/cert", projected["certificate_path"])
        supervisor.status.return_value["observation"] = {"status": "running"}
        supervisor.schedule.completion_status.return_value = {"status": "blocked", "stage": "archive",
                                                              "reason": "Archive needs reconciliation"}
        with patch.object(runner, "supervisor_module", return_value=supervisor):
            projected = runner.main(["status", "--contract", "/run/contract.json"])
        self.assertEqual(("blocked", "archive", "observe"),
                         (projected["status"], projected["diagnosis"]["stage"], projected["diagnosis"]["next_action"]))
        self.assertEqual("gate-1", projected["last_result"]["phase_id"])
        supervisor.status.return_value.pop("observation")
        with patch.object(runner, "supervisor_module", return_value=supervisor):
            projected = runner.main(["status", "--contract", "/run/contract.json"])
        self.assertEqual(("blocked", "archive", "observe"),
                         (projected["status"], projected["diagnosis"]["stage"], projected["diagnosis"]["next_action"]))
        supervisor.journal.inspect.return_value = {"status": "finished"}
        with patch.object(runner, "supervisor_module", return_value=supervisor):
            projected = runner.main(["status", "--contract", "/run/contract.json"])
        self.assertEqual(("blocked", "archive", "inspect-evidence"),
                         (projected["status"], projected["diagnosis"]["stage"], projected["diagnosis"]["next_action"]))
        self.assertEqual("gate-1", projected["diagnosis"]["uncertain_operations"][0]["operation"])
        supervisor.runtime.state.controller_binding.current.return_value = {"contract_path": "/run/contract.json",
                                                                            "contract_sha256": "a" * 64}
        supervisor.journal.inspect_current.return_value = {"status": "finished"}
        with patch.object(runner, "supervisor_module", return_value=supervisor):
            projected = runner.main(["status", "--contract", "/run/contract.json"])
        self.assertNotIn("uncertain_operations", projected["diagnosis"])
        self.assertEqual("archive", projected["diagnosis"]["stage"])

    def test_completed_run_keeps_a_distinct_exited_uncertain_outcome(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {}}
        workflow.review_budget_status.return_value = {"status": "valid", "used_passes": 0, "limit": 2,
                                                       "remaining_passes": 2}
        runtime.state.controller_binding.current.return_value = {"contract_path": "/run/contract.json",
                                                                  "contract_sha256": "a" * 64}
        journal.inspect.return_value = {"status": "finished", "result": {"exit_code": 0}}
        journal.inspect_current.return_value = journal.inspect.return_value
        unknown = {"status": "uncertain", "process": {"status": "exited"}}
        result = {"status": "completed", "last_result": {"status": "running", "stage": "gates",
                  "repo": "api", "phase_id": "gate-1"}, "unresolved_operations": [
                      {"operation": "other", "observation": unknown, "error": "Worker outcome is unconfirmed"}]}
        projected = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)
        self.assertEqual(("uncertain", "inspect-evidence"),
                         (projected["status"], projected["diagnosis"]["next_action"]))
        self.assertEqual("other", projected["diagnosis"]["uncertain_operations"][0]["operation"])
        result["unresolved_operations"][0]["observation"] = {"status": "running", "process": {"status": "exited"}}
        projected = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)
        self.assertEqual(("uncertain", "observe"),
                         (projected["status"], projected["diagnosis"]["next_action"]))
        result["unresolved_operations"][0]["observation"]["status"] = "absent"
        projected = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)
        self.assertEqual(("uncertain", "inspect-evidence"),
                         (projected["status"], projected["diagnosis"]["next_action"]))
        result.pop("unresolved_operations")
        result["controller_observations"] = [{"operation": "bootstrap-2", "controller": {
            "status": "uncertain", "last_result": {"phase_id": "other", "observation": unknown}}}]
        projected = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)
        self.assertEqual(("uncertain", "inspect-evidence"),
                         (projected["status"], projected["diagnosis"]["next_action"]))
        self.assertEqual("bootstrap-2", projected["diagnosis"]["uncertain_operations"][0]["bootstrap_operation"])
        result.pop("controller_observations")
        result["last_result"]["observation"] = unknown
        projected = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)
        self.assertEqual(("completed", "none"), (projected["status"], projected["diagnosis"]["next_action"]))
        self.assertNotIn("uncertain_operations", projected["diagnosis"])
        self.assertEqual("gate-1", projected["diagnosis"]["settled_operations"][0]["recorded"]["operation"])

    def test_wrapped_completion_revalidation_keeps_archive_scope(self):
        result = {"status": "uncertain", "stage": "bootstrap", "reconciliation_required": True,
                  "bootstrap_response": {"status": "completed"}, "controller_observation": {
                      "status": "blocked", "stage": "archive", "reason": "Archive needs reconciliation",
                      "completion_revalidation": True, "last_result": {"status": "completed", "stage": "gates",
                          "repo": "api", "phase_id": "gate-1", "observation": {"status": "running"}}}}
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual(("archive", "observe"), (diagnostic["stage"], diagnostic["next_action"]))
        self.assertEqual("Archive needs reconciliation", diagnostic["operation_reason"])
        self.assertEqual("gate-1", diagnostic["active_operations"][0]["operation"])

    def test_revalidated_phase_exit_and_other_live_operation_remain_distinct(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {}}
        runtime.state.controller_binding.current.return_value = {"contract_path": "/run/contract.json",
                                                                  "contract_sha256": "a" * 64}
        result = {"status": "blocked", "stage": "archive", "completion_revalidation": True,
                  "last_result": {"status": "completed", "stage": "gates", "repo": "api", "phase_id": "gate-1",
                                  "observation": {"status": "running"}}}
        ended = {"status": "uncertain", "process": {"status": "exited"}}
        journal.inspect.return_value = ended
        journal.inspect_current.return_value = ended
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual(("archive", "inspect-evidence"), (diagnostic["stage"], diagnostic["next_action"]))
        self.assertNotIn("active_operations", diagnostic)
        self.assertEqual("gate-1", diagnostic["uncertain_operations"][0]["operation"])
        self.assertEqual("gate-1", diagnostic["ended_operations"][0]["recorded"]["operation"])
        self.assertNotIn("settled_operations", diagnostic)
        journal.inspect.return_value = {"status": "finished"}
        for checked in ({"status": "absent"}, {"status": "running", "process": {"status": "exited"}}):
            journal.inspect_current.return_value = checked
            diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
            self.assertEqual("inspect-evidence", diagnostic["next_action"])
            self.assertEqual("gate-1", diagnostic["active_operations"][0]["operation"])
            self.assertIn("requires evidence inspection", diagnostic["uncertain_operations"][0]["observation_error"])
        for observed in ({"status": "absent"}, {"status": "running", "process": {"status": "exited"}}):
            journal.inspect.return_value = observed
            diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
            self.assertEqual("inspect-evidence", diagnostic["next_action"])
            self.assertEqual("gate-1", diagnostic["active_operations"][0]["operation"])
            self.assertIn("requires evidence inspection", diagnostic["uncertain_operations"][0]["observation_error"])
        journal.inspect.return_value = ended
        runtime.state.controller_binding.current.return_value = None
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertIn("original controller binding", diagnostic["uncertain_operations"][0]["observation_error"])
        runtime.state.controller_binding.current.return_value = {"contract_path": "/run/contract.json",
                                                                  "contract_sha256": "a" * 64}
        result["unresolved_operations"] = [{"operation": "other", "observation": {"status": "running"}}]
        journal.inspect.return_value = {"status": "absent"}
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        result.pop("unresolved_operations")
        result["phase_id"] = "archive-1"
        def inspect(_, operation):
            return {"status": "running"} if operation == "archive-1" else {"status": "finished"}
        journal.inspect.side_effect = inspect
        journal.inspect_current.return_value = {"status": "finished"}
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual(("archive", "observe"), (diagnostic["stage"], diagnostic["next_action"]))
        self.assertEqual("archive-1", diagnostic["inspected_live_operations"][0]["operation"])
        self.assertEqual("gate-1", diagnostic["settled_operations"][0]["recorded"]["operation"])

    def test_nested_exited_dependency_does_not_hide_a_different_unconfirmed_phase(self):
        outcome = {"status": "uncertain", "operation": "gate-1", "process": {"status": "exited"}}
        node = {"status": "uncertain", "phase_id": "gate-1", "dependency_observation": outcome}
        result = {"status": "uncertain", "reconciliation_required": True,
                  "controller_observations": [{"operation": "bootstrap-1", "controller": node}]}
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertEqual("gate-1", diagnostic["uncertain_operations"][0]["operation"])
        outcome["operation"] = "different-dependency"
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertEqual("gate-1", diagnostic["active_operations"][0]["operation"])
        outcome.pop("operation")
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertIsNone(diagnostic["uncertain_operations"][0]["operation"])

    def test_exited_dependency_does_not_settle_a_separate_ordinary_phase(self):
        dependency = {"status": "uncertain", "operation": "gate-1", "process": {"status": "exited"}}
        result = {"status": "uncertain", "reconciliation_required": True, "last_result": {
            "status": "uncertain", "stage": "gates", "phase_id": "gate-1", "dependency_observation": dependency}}
        self.assertEqual("inspect-evidence", diagnosis.attach(result)["diagnosis"]["next_action"])
        dependency["operation"] = "other"
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertEqual("gate-1", diagnostic["active_operations"][0]["operation"])
        dependency.pop("operation")
        self.assertEqual("observe", diagnosis.attach(result)["diagnosis"]["next_action"])
        root = {**result["last_result"], "reconciliation_required": True}
        self.assertEqual("observe", diagnosis.attach(root)["diagnosis"]["next_action"])
        dependency["operation"] = "other"
        self.assertEqual("observe", diagnosis.attach(root)["diagnosis"]["next_action"])
        dependency["operation"] = "gate-1"
        self.assertEqual("inspect-evidence", diagnosis.attach(root)["diagnosis"]["next_action"])

    def test_completed_phase_is_reconciled_without_recorded_live_observation(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {}}
        workflow.review_budget_status.return_value = {"status": "valid", "used_passes": 0, "limit": 2,
                                                       "remaining_passes": 2}
        result = {"status": "completed", "stage": "gates", "repo": "api", "phase_id": "gate-1"}
        journal.inspect.return_value = {"status": "running"}
        projected = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)
        self.assertEqual(("uncertain", "observe"), (projected["status"], projected["diagnosis"]["next_action"]))
        journal.inspect.return_value = {"status": "absent", "process": {"status": "running"}}
        projected = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)
        self.assertEqual(("uncertain", "observe"), (projected["status"], projected["diagnosis"]["next_action"]))
        journal.inspect.return_value = {"status": "running", "process": {"status": "exited"}}
        projected = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)
        self.assertEqual(("uncertain", "inspect-evidence"),
                         (projected["status"], projected["diagnosis"]["next_action"]))
        runtime.state.controller_binding.current.return_value = {"contract_path": "/run/contract.json",
                                                                  "contract_sha256": "a" * 64}
        journal.inspect.return_value = {"status": "finished", "result": {"exit_code": 0}}
        journal.inspect_current.return_value = {"status": "running"}
        projected = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)
        self.assertEqual(("uncertain", "observe"), (projected["status"], projected["diagnosis"]["next_action"]))
        for process in ({"status": "running"}, {"status": "unconfirmed"}, {}):
            journal.inspect_current.return_value = {"status": "finished", "process": process}
            projected = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)
            self.assertEqual(("uncertain", "observe"), (projected["status"], projected["diagnosis"]["next_action"]))
            self.assertNotIn("settled_operations", projected["diagnosis"])
            interrupted = {"status": "interrupted", "last_result": {"status": "running", "stage": "gates",
                           "repo": "api", "phase_id": "gate-1"}}
            projected = diagnosis.attach_budget(interrupted, "/run/contract.json", workflow, journal, runtime)
            self.assertEqual("observe", projected["diagnosis"]["next_action"])
            self.assertNotIn("settled_operations", projected["diagnosis"])
        journal.inspect_current.return_value = {"status": "finished", "process": "invalid"}
        projected = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)
        self.assertEqual(("uncertain", "inspect-evidence"),
                         (projected["status"], projected["diagnosis"]["next_action"]))
        for observed in ({"status": "uncertain", "process": None}, {"status": "unknown"}):
            journal.inspect.return_value = observed
            projected = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)
            self.assertEqual("uncertain", projected["status"])
            self.assertIn(projected["diagnosis"]["next_action"], {"observe", "inspect-evidence"})
        journal.inspect.side_effect = OSError("operation records unavailable")
        projected = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)
        self.assertEqual(("uncertain", "inspect-evidence"),
                         (projected["status"], projected["diagnosis"]["next_action"]))
        self.assertIn("operation records unavailable", projected["diagnosis"]["operation_error"])
        journal.inspect.side_effect = None
        result = {"status": "completed", "last_result": {"status": "running", "stage": "gates",
                  "repo": "api", "phase_id": "gate-1"}}
        runtime.state.controller_binding.current.return_value = {"contract_path": "/run/contract.json",
                                                                  "contract_sha256": "a" * 64}
        journal.inspect.return_value = {"status": "uncertain", "process": {"status": "exited"}}
        journal.inspect_current.return_value = journal.inspect.return_value
        projected = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)
        self.assertEqual(("uncertain", "inspect-evidence"),
                         (projected["status"], projected["diagnosis"]["next_action"]))
        self.assertIn("ended_operations", projected["diagnosis"])
        self.assertNotIn("settled_operations", projected["diagnosis"])
        self.assertEqual("gate-1", projected["diagnosis"]["uncertain_operations"][0]["operation"])

    def test_interrupted_controller_reconciles_only_the_confirmed_operation(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {}}
        workflow.review_budget_status.return_value = {"status": "valid", "used_passes": 0, "limit": 2,
                                                       "remaining_passes": 2}
        binding = {"contract_path": "/run/contract.json", "contract_sha256": "a" * 64}
        runtime.state.controller_binding.current.return_value = binding
        journal.inspect_current.side_effect = lambda *_: journal.inspect.return_value
        result = {"status": "interrupted", "last_result": {"status": "running", "stage": "gates",
                  "repo": "api", "phase_id": "gate-1"}}
        result["last_result"]["observation"] = {"status": "absent"}
        journal.inspect.return_value = {"status": "absent"}
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertIn("record is absent", diagnostic["operation_binding_error"])
        result["status"] = "uncertain"
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        journal.inspect.side_effect = OSError("operation records unavailable")
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertIn("operation records unavailable", diagnostic["operation_error"])
        result["last_result"].pop("observation")
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertEqual("gate-1", diagnostic["active_operations"][0]["operation"])
        running_observation = {"status": "running", "process": {"status": "running"}}
        result["last_result"]["observation"] = running_observation
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertEqual(running_observation, diagnostic["observation"])
        self.assertEqual(running_observation, diagnostic["active_operations"][0]["observation"])
        self.assertIn("operation records unavailable", diagnostic["operation_error"])
        result["last_result"].pop("observation")
        result["unresolved_operations"] = [{"operation": "bootstrap-2", "observation": {"status": "running"}}]
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        result.pop("unresolved_operations")
        result["status"] = "running"
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        result["status"] = "stopping"
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        journal.inspect.side_effect = None
        result["status"] = "interrupted"
        result["last_result"]["observation"] = {"status": "finished"}
        journal.inspect.return_value = {"status": "finished", "result": {"exit_code": 0}}
        runtime.state.controller_binding.current.return_value = None
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertIn("binding is unavailable", diagnostic["operation_binding_error"])
        runtime.state.controller_binding.current.return_value = binding
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("resume", diagnostic["next_action"])
        result["last_result"].pop("observation")
        journal.inspect.return_value = {"status": "finished", "result": {"exit_code": 0}}
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("resume", diagnostic["next_action"])
        self.assertNotIn("active_operations", diagnostic)
        self.assertEqual("gate-1", diagnostic["settled_operations"][0]["recorded"]["operation"])
        runtime.state.controller_binding.current.return_value = None
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertIn("binding is unavailable", diagnostic["operation_binding_error"])
        self.assertNotIn("settled_operations", diagnostic)
        runtime.state.controller_binding.current.return_value = binding
        journal.inspect_current.side_effect = None
        journal.inspect_current.return_value = {"status": "uncertain", "binding_status": "unverified"}
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertIn("binding could not be verified", diagnostic["operation_binding_error"])
        journal.inspect_current.side_effect = lambda *_: journal.inspect.return_value
        journal.inspect.return_value = {"status": "absent"}
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertIn("record is absent", diagnostic["operation_binding_error"])
        journal.inspect.return_value = {"status": "uncertain", "process": {"status": "exited"}}
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        result["unresolved_operations"] = [{"operation": "bootstrap-2", "observation": {"status": "running"}}]
        journal.inspect.return_value = {"status": "finished", "result": {"exit_code": 0}}
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertEqual("bootstrap-2", diagnostic["active_operations"][0]["operation"])
        result.pop("unresolved_operations")
        same = {"operation": "bootstrap-1", "controller": {"status": "uncertain", "contract_path": "/run/contract.json",
                "controller_contract_sha256": "a" * 64,
                "last_result": {"status": "running", "stage": "gates", "repo": "api", "phase_id": "gate-1"}}}
        result["controller_observations"] = [same]
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertEqual(1, len(diagnostic["settled_operations"]))
        self.assertEqual("bootstrap-1", diagnostic["active_operations"][0]["bootstrap_operation"])
        same["controller"]["last_result"]["observation"] = {"status": "running"}
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertTrue(any(item["kind"] == "observation" for item in diagnostic["active_operations"]))
        same["controller"]["last_result"]["dependency_observation"] = {"status": "running", "operation": "gate-1"}
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertTrue(any(item["kind"] == "dependency_observation" for item in diagnostic["active_operations"]))
        other = {"operation": "bootstrap-2", "controller": {**same["controller"], "contract_path": "/other/contract.json"}}
        result["controller_observations"].append(other)
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertEqual({"bootstrap-1", "bootstrap-2"},
                         {item["bootstrap_operation"] for item in diagnostic["active_operations"]})
        result["controller_observations"].pop()
        other = {"operation": "bootstrap-2", "controller": {**same["controller"], "controller_contract_sha256": "b" * 64}}
        result["controller_observations"].append(other)
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertEqual({"bootstrap-1", "bootstrap-2"},
                         {item["bootstrap_operation"] for item in diagnostic["active_operations"]})
        result.pop("controller_observations")
        result["last_result"] = {"status": "uncertain", "reason": "Supervisor control operation is in progress",
                                 "last_result": result["last_result"]}
        diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertEqual("controller-control", diagnostic["active_operations"][0]["kind"])

    def test_conflicting_bootstrap_response_retains_controller_diagnosis(self):
        observed = {"status": "blocked", "stage": "gates", "repo": "api", "slice_id": "a",
                    "phase_id": "gate-1", "reason": "service unavailable", "diagnostic_path": "/run/stderr",
                    "technical_retries_used": 1, "technical_retries_limit": 2}
        result = {"status": "uncertain", "stage": "bootstrap", "reconciliation_required": True,
                  "reason": "Completed bootstrap response conflicts with controller observation",
                  "bootstrap_response": {"status": "completed"}, "controller_observation": observed}
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual(("gates", "api", "a", "gate-1"),
                         tuple(diagnostic[key] for key in ("stage", "repo", "slice_id", "operation")))
        self.assertEqual(result["reason"], diagnostic["reason"])
        self.assertEqual("service unavailable", diagnostic["operation_reason"])
        self.assertEqual("service unavailable", diagnostic["controller_reason"])
        self.assertEqual({"used": 1, "limit": 2, "remaining": 1}, diagnostic["budgets"]["technical_retries"])
        self.assertEqual("/run/stderr", diagnostic["evidence"]["diagnostic_path"])
        self.assertEqual(observed, diagnostic["evidence"]["controller_observation"])
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        result["controller_observation"] = {"status": "not-started"}
        self.assertEqual("bootstrap", diagnosis.attach(result)["diagnosis"]["stage"])
        result["controller_observation"] = {"status": "uncertain", "unresolved_operations": [
            {"operation": "gate-1", "error": "Worker outcome is unconfirmed"}]}
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertEqual("gate-1", diagnostic["evidence"]["unresolved_operations"][0]["operation"])
        for key in ("observation", "dependency_observation"):
            with self.subTest(key=key):
                result["controller_observation"] = {"status": "uncertain", "last_result": {
                    "stage": "gates", key: {"status": "running"}}}
                self.assertEqual("observe", diagnosis.attach(result)["diagnosis"]["next_action"])
                result["controller_observation"]["last_result"][key] = {"status": "uncertain", "process": {"status": "exited"}}
                self.assertEqual("inspect-evidence", diagnosis.attach(result)["diagnosis"]["next_action"])
        result["unresolved_operations"] = [{"operation": "bootstrap-1", "error": "outer evidence missing"}]
        result["controller_observation"] = {"status": "uncertain", "unresolved_operations": [
            {"operation": "gate-1", "error": "Worker outcome is unconfirmed"}]}
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertEqual(["bootstrap-1", "gate-1"],
                         [item["operation"] for item in diagnostic["evidence"]["unresolved_operations"]])
        result.pop("unresolved_operations")
        result["controller_observation"] = {"status": "blocked", "reason": "guard retry limit reached",
                                            "last_result": {"stage": "gates", "reason": "service unavailable"}}
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual(result["reason"], diagnostic["reason"])
        self.assertEqual("guard retry limit reached", diagnostic["controller_reason"])
        self.assertEqual("service unavailable", diagnostic["operation_reason"])
        result["controller_observation"] = {"status": "blocked", "stage": "gates", "repo": "api",
                                            "phase_id": "gate-1", "reason": "guard retry limit reached",
                                            "technical_retries_used": 1, "technical_retries_limit": 2,
                                            "last_result": {"status": "blocked", "reason": "older result"}}
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual(("gates", "api", "gate-1"),
                         tuple(diagnostic[key] for key in ("stage", "repo", "operation")))
        self.assertEqual({"used": 1, "limit": 2, "remaining": 1}, diagnostic["budgets"]["technical_retries"])
        self.assertEqual("guard retry limit reached", diagnostic["operation_reason"])
        self.assertEqual("older result", diagnostic["last_result_reason"])
        result["controller_observation"]["last_result"]["phase_id"] = "prior-gate"
        result["controller_observation"]["diagnostic_path"] = "/run/gate-1"
        result["controller_observation"]["last_result"]["diagnostic_path"] = "/run/prior-gate"
        result["controller_observation"]["last_result"]["dependency_observation"] = {
            "status": "running", "operation": "probe-after"}
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual("observe", diagnostic["next_action"])
        self.assertEqual("gate-1", diagnostic["operation"])
        self.assertEqual("probe-after", diagnostic["active_operations"][0]["operation"])
        self.assertEqual(2, diagnostic["active_operations"][0]["layer"])
        self.assertEqual("prior-gate", diagnostic["active_operations"][0]["scope"]["phase_id"])
        self.assertEqual("/run/gate-1", diagnostic["evidence"]["diagnostic_path"])
        self.assertEqual("/run/prior-gate", diagnostic["recorded_contexts"][-1]["evidence"]["diagnostic_path"])
        result["controller_observation"]["last_result"]["phase_id"] = "prior-gate"
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertEqual(("gates", "api", "gate-1"),
                         tuple(diagnostic[key] for key in ("stage", "repo", "operation")))
        self.assertEqual("prior-gate", diagnostic["recorded_contexts"][-1]["phase_id"])
        self.assertEqual("guard retry limit reached", diagnostic["operation_reason"])
        self.assertEqual("older result", diagnostic["last_result_reason"])
        result["controller_observation"] = {"status": "blocked", "phase_id": "gate-1", "reason": "guard failed",
                                            "last_result": {"reason": "older result"}}
        diagnostic = diagnosis.attach(result)["diagnosis"]
        self.assertIsNone(diagnostic["stage"])
        self.assertEqual("gate-1", diagnostic["operation"])
        self.assertEqual("guard failed", diagnostic["operation_reason"])
        self.assertEqual("older result", diagnostic["recorded_contexts"][-1]["reason"])
        result["controller_observation"] = {"status": "uncertain", "reason": "Supervisor control operation is in progress"}
        self.assertEqual("observe", diagnosis.attach(result)["diagnosis"]["next_action"])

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
        for status, action in (("running", "observe"), ("completed", "inspect-evidence"), ("stopped", "inspect-evidence")):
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

    def test_recorded_budget_preserves_reservation_and_historical_usage(self):
        record = {"status": "blocked", "stage": "pre-review", "repo": "api", "precheck": {
            "used_passes": 1, "limit": 3, "remaining_passes": 1, "reserved_passes": 1,
            "historical_used_passes": 2, "cumulative_used_passes": 3}}
        budget = diagnosis.attach(record)["diagnosis"]["budgets"]["review_fix"]
        self.assertEqual({"used": 1, "limit": 3, "remaining": 1, "reserved": 1,
                          "historical_used": 2, "cumulative_used": 3}, budget)
        record["precheck"] = {"status": "blocked", "budget": record["precheck"]}
        self.assertEqual(budget, diagnosis.attach(record)["diagnosis"]["budgets"]["review_fix"])
        record["precheck"] = record["precheck"]["budget"]
        record["precheck"].update(reserved_passes=True, historical_used_passes=-1, cumulative_used_passes="3")
        self.assertNotIn("review_fix", diagnosis.attach(record)["diagnosis"]["budgets"])

    def test_blocker_requires_inspection_and_bootstrap_interruption_repeats_auto(self):
        self.assertEqual("inspect-evidence", diagnosis.describe({"status": "blocked"})["next_action"])
        self.assertEqual("repeat-auto", diagnosis.describe({"status": "interrupted", "bootstrap_dir": "/run"})["next_action"])
        self.assertEqual("resume", diagnosis.describe({"status": "interrupted", "contract_path": "/run/contract.json"})["next_action"])

    def test_audited_repo_and_slice_budgets_are_reported_with_reservations(self):
        repo_budget = {"status": "valid", "used_passes": 2, "limit": 4, "remaining_passes": 1,
                       "reserved_passes": 1, "historical_used_passes": 3, "cumulative_used_passes": 5,
                       "state_path": "/run/api/state.json",
                       "source_matches_state": True, "gate_fix_budget": {"cumulative_used_attempts": 2,
                       "limit": 3, "remaining_attempts": 1}}
        slice_budget = {"status": "valid", "used_passes": 1, "limit": 5, "remaining_passes": 4,
                        "historical_used_passes": 2, "cumulative_used_passes": 3}
        workflow = Mock()
        workflow.review_budget_status.side_effect = [repo_budget, slice_budget]
        result = diagnosis.attach_budget({"status": "blocked", "repo": "api", "slice_id": "part"},
                                         "/run/contract.json", workflow)["diagnosis"]
        self.assertEqual({"used": 2, "limit": 4, "remaining": 1, "reserved": 1, "historical_used": 3,
                          "cumulative_used": 5},
                         result["budgets"]["review_fix"])
        self.assertEqual({"used": 2, "limit": 3, "remaining": 1}, result["budgets"]["gate_fix"])
        self.assertEqual(4, result["budgets"]["slice_review_fix"]["remaining"])
        self.assertEqual(3, result["budgets"]["slice_review_fix"]["cumulative_used"])
        workflow.review_budget_status.assert_any_call("/run/contract.json", "api", slice_id="part")

    def test_inconsistent_repair_budget_is_not_reported_as_available(self):
        invalid = {"status": "valid", "used_passes": 2, "limit": 2, "remaining_passes": 1,
                   "gate_fix_budget": {"cumulative_used_attempts": 0, "limit": 2, "remaining_attempts": 2}}
        result = {"status": "blocked", "repo": "api", "precheck": invalid}
        self.assertNotIn("review_fix", diagnosis.recorded_budgets(result))
        workflow = Mock()
        workflow.review_budget_status.return_value = invalid
        observed = diagnosis.attach_budget(result, "/run/contract.json", workflow)["diagnosis"]
        self.assertNotIn("review_fix", observed["budgets"])
        self.assertNotIn("gate_fix", observed["budgets"])
        self.assertEqual("inspect-evidence", observed["next_action"])
        self.assertIn("inconsistent", observed["budget_error"])

        valid = {"status": "valid", "used_passes": 0, "limit": 2, "remaining_passes": 2,
                 "gate_fix_budget": {"cumulative_used_attempts": 2, "limit": 2, "remaining_attempts": 1}}
        workflow.review_budget_status.return_value = valid
        observed = diagnosis.attach_budget({"status": "blocked", "repo": "api", "precheck": valid},
                                           "/run/contract.json", workflow)["diagnosis"]
        self.assertNotIn("gate_fix", observed["budgets"])
        self.assertEqual("inspect-evidence", observed["next_action"])
        self.assertIn("Gate repair budget counters", observed["budget_error"])
        completed = diagnosis.attach_budget({"status": "completed", "repo": "api"},
                                            "/run/contract.json", workflow)
        self.assertEqual("uncertain", completed["status"])
        self.assertEqual("completed", completed["recorded_status"])
        self.assertEqual("inspect-evidence", completed["diagnosis"]["next_action"])

    def test_unavailable_budget_does_not_offer_new_work(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {"recovery_retries": 1}}
        ledger, spec = Mock(), Mock()
        ledger.history.return_value = []
        valid = {"status": "valid", "used_passes": 1, "limit": 2, "remaining_passes": 1}
        for unavailable_slice in (False, True):
            for status, action in (("blocked", "inspect-evidence"), ("stopped", "inspect-evidence"),
                                   ("running", "observe"), ("completed", "inspect-evidence")):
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
        completed = {"status": "completed", "repo": "api"}
        for observed, action in (({"status": "running"}, "observe"),
                                 ({"status": "finished"}, "inspect-evidence"),
                                 ({"status": "absent"}, "inspect-evidence")):
            journal.inspect.return_value = observed
            with self.subTest(completed_pending=observed), \
                 patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
                 patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
                projected = diagnosis.attach_budget(completed, "/run/contract.json", workflow, journal, runtime)
            self.assertEqual(("uncertain", "completed", action),
                             (projected["status"], projected["recorded_status"], projected["diagnosis"]["next_action"]))
        journal.inspect.return_value = {"status": "running"}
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
                                 ({"status": "absent", "process": {"status": "running"}}, "observe"),
                                 ({"status": "finished", "process": {"status": "running"}}, "observe"),
                                 ({"status": "absent", "process": {}}, "observe"),
                                 ({"status": "absent", "process": {"status": "exited"}}, "inspect-evidence"),
                                 ({"status": "uncertain", "process": {"status": "exited"}}, "inspect-evidence"),
                                 ({"status": "running", "process": {"status": "exited"}}, "inspect-evidence"),
                                 ({"status": "absent"}, "recover")):
            journal.inspect.return_value = observed
            with self.subTest(same_blocker=observed), \
                 patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
                 patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
                diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
            self.assertEqual(action, diagnostic["next_action"])
            if observed.get("process", {}).get("status") == "exited":
                self.assertEqual("after-1", diagnostic["uncertain_operations"][0]["operation"])
        journal.inspect.return_value = {"status": "invalid"}
        with patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
             patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
            diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertIn("observation is invalid", diagnostic["budget_error"])
        journal.inspect.return_value = {"status": "absent", "process": "invalid"}
        with patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
             patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
            diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
        self.assertEqual("inspect-evidence", diagnostic["next_action"])
        self.assertIn("process observation is invalid", diagnostic["budget_error"])
        bootstrap_result = {**result, "stage": "bootstrap", "phase_id": "bootstrap-1",
                            "bootstrap_response": {"status": "blocked"}, "controller_observation": {"status": "not-started"}}
        for observed, action in (({"status": "absent"}, "inspect-evidence"), ({"status": "running"}, "observe")):
            journal.inspect.reset_mock()
            journal.inspect.return_value = observed
            with self.subTest(bootstrap=observed), \
                 patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
                 patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
                diagnostic = diagnosis.attach_budget(bootstrap_result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
            self.assertEqual(action, diagnostic["next_action"])
            journal.inspect.assert_called_once_with(Path("/run/operations"), "after-1")

    def test_unconfirmed_independent_outcome_prevents_recovery_or_resume_hint(self):
        journal, runtime, workflow = Mock(), Mock(), Mock()
        workflow.contract.return_value = {"autonomy": {"recovery_retries": 3}}
        workflow.review_budget_status.return_value = {"status": "valid", "used_passes": 0, "limit": 2,
                                                       "remaining_passes": 2}
        ledger, spec = Mock(), Mock()
        task = {"state_sha256": "sha", "phase_id": "phase", "check_id": "check"}
        request = {"blocker": "current", "reason": "fixed"}
        ledger.probe.identifier.return_value = "after-1"
        result = {"status": "blocked", "repo": "api", "blocker": "current", "unresolved_operations": [{
            "operation": "other", "observation": {"status": "uncertain", "process": {"status": "exited"}}}]}
        cases = [([], {"status": "absent"}, "inspect-evidence"),
                 ([(request, Path("/run/pending.json"), "sha", {"status": "available"}, None, task)],
                  {"status": "absent"}, "inspect-evidence"),
                 ([(request, Path("/run/pending.json"), "sha", None, None, task)],
                  {"status": "absent"}, "inspect-evidence"),
                 ([(request, Path("/run/pending.json"), "sha", None, None, task)],
                  {"status": "running"}, "observe")]
        for entries, observed, action in cases:
            ledger.history.return_value = entries
            journal.inspect.return_value = observed
            with self.subTest(entries=entries, observed=observed), \
                 patch.object(diagnosis.importlib.util, "spec_from_file_location", return_value=spec), \
                 patch.object(diagnosis.importlib.util, "module_from_spec", return_value=ledger):
                diagnostic = diagnosis.attach_budget(result, "/run/contract.json", workflow, journal, runtime)["diagnosis"]
            self.assertEqual(action, diagnostic["next_action"])
            self.assertEqual("other", diagnostic["uncertain_operations"][0]["operation"])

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
        projected = diagnosis.attach_budget(completed, "/run/contract.json", workflow, journal, runtime)
        self.assertEqual(("uncertain", "completed", "inspect-evidence"),
                         (projected["status"], projected["recorded_status"], projected["diagnosis"]["next_action"]))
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
