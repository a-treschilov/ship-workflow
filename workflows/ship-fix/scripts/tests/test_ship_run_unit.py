"""Check controller-join decisions without starting another worker."""

import importlib.util
import hashlib
from contextlib import contextmanager, nullcontext
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location("ship_run_unit_subject", Path(__file__).resolve().parents[1] / "ship_run.py")
subject = importlib.util.module_from_spec(spec)
spec.loader.exec_module(subject)


class ControllerJoinTests(unittest.TestCase):
    def test_bound_resume_rejects_replaced_host_blocker(self):
        bootstrap, supervisor = Mock(), Mock()
        bootstrap.state.controller_binding.scope.return_value = nullcontext()
        supervisor.stopped_attribution_observation.return_value = None
        saved = {"status": "blocked", "stage": "implementation", "repo": "api", "phase_id": "same",
                 "failure": "pre-intent", "blocker": "original"}
        supervisor.status.return_value = saved
        supervisor.paths.return_value = Path("/run/operations")
        supervisor.journal.read.return_value = ({**saved, "blocker": "different"}, "ignored")
        selection = (bootstrap, supervisor, Path("/run/contract.json"), (), Path("/run/contract.json"))
        with patch.object(subject, "bound_controller_selection", return_value=selection):
            with self.assertRaisesRegex(ValueError, "status changed"):
                subject.bound_resume("/run/contract.json", "a" * 64, "b" * 64, "[]", "{}")
        supervisor.start.assert_not_called()

    def test_bound_resume_does_not_restart_an_unrelated_review_blocker(self):
        bootstrap, supervisor = Mock(), Mock()
        bootstrap.state.controller_binding.scope.return_value = nullcontext()
        current = {"status": "blocked", "stage": "review", "reason": "Reviewer explicitly blocked"}
        supervisor.status.return_value = current
        supervisor.stopped_attribution_observation.return_value = None
        selection = (bootstrap, supervisor, Path("/run/contract.json"), (), Path("/run/contract.json"))
        with patch.object(subject, "bound_controller_selection", return_value=selection):
            self.assertEqual(current, subject.bound_resume("/run/contract.json", "a" * 64, "b" * 64, "[]", "{}"))
        supervisor.start.assert_not_called()

    def test_attribution_resume_hint_requires_original_binding_and_no_other_unresolved_work(self):
        supervisor = Mock()
        previous = {"deadline_at": "deadline", "phase_id": "attribution"}
        supervisor.stopped_attribution_observation.return_value = previous
        supervisor.journal.autonomous_deadline.return_value = "original"
        supervisor.journal.parse_deadline.return_value = "original"
        current = {"status": "uncertain", "reason": "Attribution resume requires the original controller policy binding",
                   "last_result": {"status": "stopped"}}
        result = {"diagnosis": {"next_action": "observe"}}
        subject.supported_stopped_attribution_action(result, current, supervisor, Path("/run/contract.json"), ())
        self.assertEqual("resume", result["diagnosis"]["next_action"])
        for extra, policy, diagnostic in (({"unresolved_operations": [{"operation": "other"}]}, (), {}),
                                          ({}, (("/repo", ("private",)),), {}),
                                          ({}, (), {"active_operations": [{"operation": "other"}]}),
                                          ({}, (), {"uncertain_operations": [{"operation": None}]}),
                                          ({}, (), {"budget_error": "budget audit unavailable"})):
            blocked = {"diagnosis": {"next_action": "observe", **diagnostic}, **extra}
            subject.supported_stopped_attribution_action(blocked, current, supervisor, Path("/run/contract.json"), policy)
            self.assertEqual("observe", blocked["diagnosis"]["next_action"])

    def test_bound_resume_rejoins_stopped_attribution_after_cancelled_launch(self):
        with tempfile.TemporaryDirectory() as temporary:
            contract = Path(temporary) / "contract.json"
            contract.write_text("{}")
            digest = hashlib.sha256(contract.read_bytes()).hexdigest()
            bootstrap, supervisor = Mock(), Mock()
            bootstrap.state.controller_binding.scope.return_value = nullcontext()
            bootstrap.state.capture_open.side_effect = lambda path: open(path, "rb")
            previous = {"status": "running", "stage": "slice-check-attribution", "phase_id": "first"}
            saved = {"status": "stopped", "last_result": previous}
            supervisor.status.return_value = {"status": "stopped", "reason": "Stop requested before controller dispatch",
                                              "launch_observation": {"status": "cancelled"}, "last_result": saved}
            supervisor.stopped_attribution_observation.side_effect = lambda record: previous if record == saved else None
            supervisor.paths.return_value = Path(temporary) / "operations"
            config = {"contract_path": str(contract), "project_root": temporary, "executable": "/host", "host": "codex"}
            supervisor.journal.read.side_effect = [(saved, "status"), (config, "config")]
            selection = (bootstrap, supervisor, contract, (), contract)
            with patch.object(subject, "bound_controller_selection", return_value=selection), \
                 patch.object(subject, "start_or_join", return_value={"status": "running"}) as start:
                result = subject.bound_resume(str(contract), digest, "config", "[]", "{}")
            self.assertEqual("running", result["status"])
            self.assertEqual(saved, start.call_args.kwargs["previous"])

    def test_bound_resume_rejects_replaced_stopped_attribution(self):
        bootstrap, supervisor = Mock(), Mock()
        bootstrap.state.controller_binding.scope.return_value = nullcontext()
        previous = {"status": "running", "stage": "slice-check-attribution", "phase_id": "first"}
        saved = {"status": "stopped", "last_result": previous}
        changed = {"status": "stopped", "last_result": {**previous, "phase_id": "second"}}
        supervisor.status.return_value = {"status": "uncertain", "last_result": saved}
        supervisor.stopped_attribution_observation.return_value = previous
        supervisor.paths.return_value = Path("/run/operations")
        supervisor.journal.read.return_value = (changed, "ignored")
        selection = (bootstrap, supervisor, Path("/run/contract.json"), (), Path("/run/contract.json"))
        with patch.object(subject, "bound_controller_selection", return_value=selection):
            with self.assertRaisesRegex(ValueError, "status changed"):
                subject.bound_resume("/run/contract.json", "a" * 64, "b" * 64, "[]", "{}")
        supervisor.start.assert_not_called()

    def test_conflicting_bootstrap_does_not_recommend_resuming_preflight(self):
        result = {"status": "uncertain", "reconciliation_required": True,
                  "controller_observation": {"status": "blocked"},
                  "diagnosis": {"stage": "preflight", "next_action": "inspect-evidence",
                                "evidence": {"preflight_recovery_path": "/run/recovery.json"}}}
        self.assertEqual("inspect-evidence", subject.supported_bound_actions(result)["diagnosis"]["next_action"])

    def test_control_lock_without_live_status_is_uncertain_not_restarted(self):
        supervisor = Mock()
        supervisor.start.side_effect = ValueError("Supervisor is already running")
        previous = {"status": "blocked", "reason": "old blocker"}
        supervisor.status.return_value = {"status": "uncertain", "last_result": previous}
        result = subject.start_or_join(supervisor, Path("/project"), Path("/run/contract.json"), "codex", "/host")
        self.assertEqual("uncertain", result["status"])
        self.assertEqual(previous, result["last_result"])
        supervisor.start.assert_called_once()
        supervisor.status.assert_called_once()

    def test_live_controller_is_joined_and_other_errors_remain_errors(self):
        supervisor = Mock()
        supervisor.load.return_value.attach_budget.side_effect = lambda combined, *_: combined
        supervisor.start.side_effect = ValueError("Supervisor is already running")
        supervisor.status.return_value = {"status": "running", "last_result": {"stage": "gates"}}
        self.assertEqual(supervisor.status.return_value,
                         subject.start_or_join(supervisor, Path("/project"), Path("/run/contract.json"), "codex", "/host"))
        supervisor.status.return_value = {"status": "completed"}
        supervisor.schedule.completion_status.return_value = {"status": "blocked", "reason": "evidence changed"}
        result = subject.start_or_join(supervisor, Path("/project"), Path("/run/contract.json"), "codex", "/host",
                                       previous={"status": "blocked"})
        self.assertEqual("evidence changed", result["reason"])
        result = subject.start_or_join(supervisor, Path("/project"), Path("/run/contract.json"), "codex", "/host",
                                       previous={"status": "completed"})
        self.assertEqual("uncertain", result["status"])
        supervisor.status.return_value = {"status": "not-started"}
        supervisor.start.side_effect = [ValueError("Supervisor is already running"), ValueError("Autonomous deadline reached")]
        with self.assertRaisesRegex(ValueError, "Autonomous deadline reached"):
            subject.start_or_join(supervisor, Path("/project"), Path("/run/contract.json"), "codex", "/host")
        supervisor.start.side_effect = ValueError("Invalid controller binding")
        with self.assertRaisesRegex(ValueError, "Invalid controller binding"):
            subject.start_or_join(supervisor, Path("/project"), Path("/run/contract.json"), "codex", "/host")

    def test_completion_revalidation_keeps_live_operation_in_both_join_paths(self):
        path = Path(__file__).resolve().parents[2] / "lib/status_diagnosis.py"
        spec = importlib.util.spec_from_file_location("ship_join_diagnosis_test", path)
        diagnosis = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(diagnosis)
        supervisor = Mock()
        supervisor.load.return_value = diagnosis
        supervisor.workflow.contract.return_value = {"autonomy": {}}
        supervisor.workflow.review_budget_status.return_value = {"status": "valid", "used_passes": 0,
                                                                 "limit": 2, "remaining_passes": 2}
        supervisor.journal.inspect.return_value = {"status": "running"}
        supervisor.schedule.completion_status.return_value = {"status": "completed", "certificate_path": "/run/cert"}
        current = {"status": "completed", "stage": "gates", "repo": "api", "phase_id": "gate-1"}
        supervisor.start.return_value = current
        args = (supervisor, Path("/project"), Path("/run/contract.json"), "codex", "/host")
        result = subject.start_or_join(*args)
        self.assertEqual(("uncertain", "completed", "observe"),
                         (result["status"], result["recorded_status"], result["diagnosis"]["next_action"]))
        self.assertEqual("/run/cert", result["certificate_path"])
        supervisor.start.side_effect = ValueError("Supervisor is already running")
        supervisor.status.return_value = current
        result = subject.start_or_join(*args, previous={"status": "blocked"})
        self.assertEqual(("uncertain", "observe"), (result["status"], result["diagnosis"]["next_action"]))
        supervisor.runtime.guard.side_effect = ValueError("read_excludes")
        result = subject.start_or_join(*args, previous={"status": "blocked"})
        self.assertEqual(("uncertain", True, current),
                         (result["status"], result["reconciliation_required"], result["last_result"]))
        supervisor.runtime.guard.side_effect = None
        supervisor.workflow.contract.side_effect = ValueError("contract evidence changed")
        result = subject.start_or_join(*args, previous={"status": "blocked"})
        self.assertEqual(("uncertain", True, current),
                         (result["status"], result["reconciliation_required"], result["last_result"]))
        self.assertIn("contract evidence changed", result["reason"])

    def test_completion_revalidation_uses_supplied_controller_binding(self):
        path = Path(__file__).resolve().parents[2] / "lib/status_diagnosis.py"
        spec = importlib.util.spec_from_file_location("ship_join_bound_diagnosis_test", path)
        diagnosis = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(diagnosis)
        supervisor = Mock()
        supervisor.load.return_value = diagnosis
        supervisor.workflow.contract.return_value = {"autonomy": {}}
        supervisor.workflow.review_budget_status.return_value = {"status": "valid", "used_passes": 0,
                                                                 "limit": 2, "remaining_passes": 2}
        supervisor.journal.inspect.return_value = {"status": "finished"}
        supervisor.journal.inspect_current.return_value = {"status": "finished"}
        supervisor.schedule.completion_status.return_value = {"status": "completed", "certificate_path": "/run/cert"}
        current = {"status": "completed", "stage": "gates", "repo": "api", "phase_id": "gate-1"}
        supervisor.start.return_value = current
        contract = Path("/run/contract.json")
        policy, digest = (("/repo", ("private",)),), "a" * 64
        @contextmanager
        def scope(path, inherited, selected):
            self.assertEqual((contract, policy, digest), (path, inherited, selected))
            supervisor.runtime.state.controller_binding.current.return_value = {"contract_path": str(path),
                                                                                "contract_sha256": selected}
            try:
                yield
            finally:
                supervisor.runtime.state.controller_binding.current.return_value = None
        supervisor.runtime.state.controller_binding.scope.side_effect = scope
        args = (supervisor, Path("/project"), contract, "codex", "/host")
        for concurrent in (False, True):
            if concurrent:
                supervisor.start.side_effect = ValueError("Supervisor is already running")
                supervisor.status.return_value = current
                supervisor.journal.file_sha256.return_value = digest
            result = subject.start_or_join(*args, previous={"status": "blocked"},
                                           expected_contract_sha256=digest, inherited_policy=policy)
            self.assertEqual(("completed", "none"), (result["status"], result["diagnosis"]["next_action"]))
        self.assertEqual(2, supervisor.journal.inspect_current.call_count)

    def test_completion_diagnosis_error_preserves_archive_blocker(self):
        supervisor = Mock()
        supervisor.workflow.contract.return_value = {}
        supervisor.schedule.completion_status.return_value = {"status": "blocked", "stage": "archive",
                                                              "reason": "Archive needs reconciliation"}
        supervisor.runtime.guard.side_effect = ValueError("read_excludes")
        current = {"status": "completed", "phase_id": "gate-1", "stage": "gates", "repo": "api",
                   "observation": {"status": "running"}, "technical_retries_used": 1,
                   "technical_retries_limit": 2}
        result = subject.diagnose_completion(supervisor, Path("/run/contract.json"), current)
        self.assertEqual(("uncertain", "archive", "Archive needs reconciliation", current),
                         (result["status"], result["stage"], result["reason"], result["last_result"]))
        self.assertEqual("read_excludes", result["diagnosis_error"])
        self.assertEqual(("archive", "observe"), (result["diagnosis"]["stage"], result["diagnosis"]["next_action"]))
        self.assertEqual("gate-1", result["diagnosis"]["active_operations"][0]["operation"])
        self.assertEqual({"used": 1, "limit": 2, "remaining": 1},
                         result["diagnosis"]["recorded_contexts"][-1]["budgets"]["technical_retries"])

    def test_unverified_preserves_the_original_reason_with_or_without_diagnosis_module(self):
        path = Path(__file__).resolve().parents[2] / "lib/status_diagnosis.py"
        spec = importlib.util.spec_from_file_location("ship_unverified_reason_test", path)
        diagnosis = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(diagnosis)
        recorded = {"status": "blocked", "stage": "gates", "reason": "service unavailable"}
        for module in (None, diagnosis):
            result = subject.unverified(recorded, "diagnosis unavailable", module)
            self.assertEqual("service unavailable", result["recorded_reason"])
            self.assertEqual("service unavailable", result["diagnosis"]["recorded_reason"])
            self.assertEqual("inspect-evidence", result["diagnosis"]["next_action"])

    def test_resume_joins_control_in_progress_before_configuration_exists(self):
        supervisor = Mock()
        supervisor.status.return_value = {"status": "uncertain", "reason": "Supervisor control operation is in progress"}
        result = subject.resume(supervisor, Path("/run/contract.json"))
        self.assertEqual("uncertain", result["status"])
        supervisor.journal.read.assert_not_called()
        supervisor.start.assert_not_called()

    def test_resume_does_not_restart_when_request_lock_is_busy(self):
        supervisor = Mock()
        supervisor.status.side_effect = TimeoutError("Supervisor request lock is busy")
        result = subject.resume(supervisor, Path("/run/contract.json"))
        self.assertEqual("uncertain", result["status"])
        supervisor.start.assert_not_called()
        supervisor.status.side_effect = TimeoutError("different failure")
        with self.assertRaisesRegex(TimeoutError, "different failure"):
            subject.resume(supervisor, Path("/run/contract.json"))

    def test_start_does_not_repeat_when_request_lock_is_busy(self):
        supervisor = Mock()
        supervisor.start.side_effect = TimeoutError("Supervisor request lock is busy")
        result = subject.start_or_join(supervisor, Path("/project"), Path("/run/contract.json"), "codex", "/host")
        self.assertEqual("uncertain", result["status"])
        supervisor.start.assert_called_once()
        supervisor.status.assert_not_called()

    def test_disappeared_competing_start_is_rechecked_once(self):
        supervisor = Mock()
        supervisor.start.side_effect = [ValueError("Supervisor is already running"), {"status": "running"}]
        supervisor.status.return_value = {"status": "not-started"}
        result = subject.start_or_join(supervisor, Path("/project"), Path("/run/contract.json"), "codex", "/host")
        self.assertEqual("running", result["status"])
        self.assertEqual(2, supervisor.start.call_count)

    def test_new_terminal_observation_is_not_restarted(self):
        supervisor = Mock()
        supervisor.start.side_effect = ValueError("Supervisor is already running")
        before = {"status": "blocked", "reason": "previous", "at": "before"}
        supervisor.status.return_value = {"status": "stopped", "reason": "stop requested", "at": "after"}
        result = subject.start_or_join(supervisor, Path("/project"), Path("/run/contract.json"), "codex", "/host",
                                       previous=before)
        self.assertEqual("stopped", result["status"])
        supervisor.start.assert_called_once()
        supervisor.status.return_value = before
        result = subject.start_or_join(supervisor, Path("/project"), Path("/run/contract.json"), "codex", "/host",
                                       previous=before)
        self.assertEqual("uncertain", result["status"])
        self.assertEqual(before, result["last_result"])


if __name__ == "__main__":
    unittest.main()
