"""Check controller-join decisions without starting another worker."""

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock


spec = importlib.util.spec_from_file_location("ship_run_unit_subject", Path(__file__).resolve().parents[1] / "ship_run.py")
subject = importlib.util.module_from_spec(spec)
spec.loader.exec_module(subject)


class ControllerJoinTests(unittest.TestCase):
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
