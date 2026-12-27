"""Exercise scheduler integration with real state, filesystem and process boundaries."""

from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

from autonomous_schedule_fixtures import planner
from autonomous_schedule_fixtures import (
    AutonomousScheduleFixture, bootstrap, schedule, supervisor, workflow,
)


class AutonomousScheduleIntegrationTests(AutonomousScheduleFixture, unittest.TestCase):
    def test_start_rechecks_terminal_status_under_request_lock(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        observed = {"status": "stopped", "reason": "stop requested", "at": "after"}
        supervisor.journal.publish(directory / "supervisor-status.json", observed)
        supervisor.journal.publish(directory / "supervisor-stop.json", {"requested": True})
        previous = {"status": "blocked", "reason": "old blocker", "at": "before"}
        with patch.object(supervisor.subprocess, "Popen") as launch:
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable), expected_status=previous)
        self.assertEqual(observed, result)
        launch.assert_not_called()
        self.assertTrue((directory / "supervisor-stop.json").exists())
        lock = os.open(directory / "supervisor.lock", os.O_RDWR)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(lock)

    def test_missing_request_lock_is_not_reported_as_not_started(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        with patch.object(supervisor, "verify_request_lock", side_effect=FileNotFoundError("lock removed")):
            with self.assertRaisesRegex(FileNotFoundError, "lock removed"):
                supervisor.status(self.contract)

    def test_status_reports_uncertainty_when_request_lock_is_busy(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        with patch.object(supervisor, "acquire_request_lock", side_effect=TimeoutError("Supervisor request lock is busy")):
            self.assertEqual("uncertain", supervisor.status(self.contract)["status"])

    def test_status_reports_uncertainty_while_start_holds_control_lock(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor.lock").touch(mode=0o600)
        control_path = directory / "supervisor-control.lock"
        control_path.touch(mode=0o600)
        supervisor.journal.publish(directory / "supervisor-status.json", {"status": "blocked", "reason": "earlier blocker"})
        descriptor = os.open(control_path, os.O_RDWR)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            current = supervisor.status(self.contract)
            self.assertEqual("uncertain", current["status"])
            self.assertEqual("earlier blocker", current["last_result"]["reason"])
        finally:
            os.close(descriptor)

    def test_status_reports_first_start_before_controller_lock_exists(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        control_path = directory / "supervisor-control.lock"
        control_path.touch(mode=0o600)
        descriptor = os.open(control_path, os.O_RDWR)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual("uncertain", supervisor.status(self.contract)["status"])
        finally:
            os.close(descriptor)
        self.assertEqual("not-started", supervisor.status(self.contract)["status"])

    def test_status_does_not_take_controller_lock_during_a_start_request(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor.lock").touch(mode=0o600)
        with supervisor.workflow.state.open_directory(directory) as parent:
            held = supervisor.acquire_request_lock(parent)
            original = supervisor.acquire_request_lock
            entered = threading.Event()
            def waiting_request(fd):
                entered.set()
                return original(fd)
            controller = os.open(directory / "supervisor.lock", os.O_RDWR)
            try:
                with patch.object(supervisor, "acquire_request_lock", side_effect=waiting_request), ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(supervisor.status, self.contract)
                    self.assertTrue(entered.wait(2), "status did not request the serialization lock")
                    fcntl.flock(controller, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(controller, fcntl.LOCK_UN)
                    os.close(held)
                    held = None
                    self.assertEqual("not-started", future.result(timeout=3)["status"])
            finally:
                if held is not None:
                    os.close(held)
                os.close(controller)

    def test_start_waits_for_status_request_before_taking_control_lock(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        with supervisor.workflow.state.open_directory(directory) as parent:
            held = supervisor.acquire_request_lock(parent)
            original_request, original_lock = supervisor.acquire_request_lock, supervisor.lock_file
            entered = threading.Event()
            def waiting_request(fd):
                entered.set()
                return original_request(fd)
            def stop_at_control(fd, name):
                if name == "supervisor-control.lock":
                    raise ValueError("request acquired before control")
                return original_lock(fd, name)
            try:
                with patch.object(supervisor, "acquire_request_lock", side_effect=waiting_request), \
                     patch.object(supervisor, "lock_file", side_effect=stop_at_control), ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(supervisor.start, self.project, self.contract, "codex", str(self.executable))
                    self.assertTrue(entered.wait(2), "start did not request the serialization lock")
                    self.assertFalse((directory / "supervisor-control.lock").exists())
                    os.close(held)
                    held = None
                    with self.assertRaisesRegex(ValueError, "request acquired before control"):
                        future.result(timeout=3)
            finally:
                if held is not None:
                    os.close(held)

    def test_supervisor_persists_scope_reconciliation_diagnostics(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        lock_path = directory / "supervisor.lock"
        lock_path.touch()
        control_path = directory / "supervisor-control.lock"
        control_path.touch()
        control_path.chmod(0o600)
        lock = os.open(lock_path, os.O_RDWR)
        self.addCleanup(os.close, lock)
        config = {"contract_path": self.contract, "contract_sha256": workflow.sha(self.contract),
                  "project_root": str(self.project), "host": "codex", "executable": str(self.executable),
                  "control_device": control_path.stat().st_dev, "control_inode": control_path.stat().st_ino}
        supervisor.journal.publish(directory / "supervisor-config.json", config)
        result = {"status": "blocked", "reason": "scope retries exhausted", "unregistered_paths": ["new.txt"],
                  "technical_retries_used": 0, "scope_reconciliation_retries_used": 2,
                  "scope_reconciliation_retries_limit": 2}
        with patch.object(supervisor.schedule, "step", return_value=result):
            supervisor.worker(config, lock)
        saved = json.loads((directory / "supervisor-status.json").read_text())
        for key, value in result.items():
            self.assertEqual(value, saved[key])

    def test_unconfirmed_attribution_does_not_consume_controller_retry(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        attribution = schedule.load("slice_failed_check_attribution")
        error = attribution.UnconfirmedFailedCheck("auto-gates-fixture", {"status": "uncertain", "process": {"status": "exited"}})
        def step(*args, **kwargs):
            return {**attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                          kind="gates", verify_models=False), "repo": "api"}
        with patch.object(attribution, "prepare", side_effect=error), patch.object(supervisor.schedule, "step", side_effect=step):
            supervisor.worker(config, lock)
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual(("blocked", "slice-check-attribution", "auto-gates-fixture"),
                         (saved["status"], saved["stage"], saved["phase_id"]))
        self.assertEqual(("api", "gates"), (saved["repo"], saved["check_stage"]))
        self.assertTrue(saved["reconciliation_required"])
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_inaccessible_or_unbound_check_preserves_possibly_live_operation_in_status(self):
        attribution = schedule.load("slice_failed_check_attribution")
        diagnosis = supervisor.load("status_diagnosis")
        for observation in ({"status": "unavailable", "reason": "journal cannot be inspected"},
                            {"status": "absent"},
                            {"status": "invalid-observation"},
                            {"status": []},
                            {"status": "uncertain", "binding_status": "unverified",
                             "observation": {"status": "finished"}}):
            with self.subTest(observation=observation):
                error = attribution.UnconfirmedFailedCheck("auto-gates-fixture", observation)
                result = {**attribution.unconfirmed_status(error), "repo": "api", "check_stage": "gates"}
                diagnosed = diagnosis.attach(result)["diagnosis"]
                self.assertEqual("uncertain", result["status"])
                self.assertTrue(result["reconciliation_required"])
                self.assertEqual("observe", diagnosed["next_action"])
                self.assertEqual("auto-gates-fixture", diagnosed["active_operations"][0]["operation"])
                self.assertTrue(diagnosed["observation"]["possibly_live"])

    def test_supervisor_observes_original_attribution_before_returning_to_scheduler(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        state_hash, suffix = "a" * 64, "b" * 64
        identifier = "auto-slice-check-attribution-" + state_hash + "-" + suffix
        failed = "auto-pre-review-" + state_hash
        initial = {"status": "running", "stage": "slice-check-attribution", "repo": "api",
                   "check_stage": "pre-review", "phase_id": identifier, "failed_phase_id": failed,
                   "deadline_at": (datetime.now().astimezone() + timedelta(hours=1)).isoformat()}
        attribution_path = Path(self.contract).parent / "api" / "failed-check-attribution" / (identifier + ".json")
        attribution_path.parent.mkdir(parents=True, exist_ok=True)
        attribution_path.write_text('{}')
        seen = []
        def observe(*args, **kwargs):
            binding = supervisor.workflow.state.controller_binding.current()
            self.assertEqual(config["contract_sha256"], binding["contract_sha256"])
            self.assertEqual((identifier, failed), (kwargs["observe_phase_id"], kwargs["failed_phase_id"]))
            seen.append(kwargs)
            return ({"status": "running", "stage": "slice-check-attribution", "phase_id": identifier,
                     "failed_phase_id": failed, "observation": {"status": "running"}} if len(seen) == 1 else
                    {"status": "attributed", "stage": "slice-check-attribution", "phase_id": identifier,
                     "failed_phase_id": failed, "attribution_path": str(attribution_path),
                     "attribution_sha256": workflow.sha(attribution_path)})
        observer = Mock(advance=Mock(side_effect=observe),
                        require_current_attribution=Mock(return_value={"status": "finished"}))
        original_load = supervisor.load
        def load_module(name):
            return observer if name == "slice_failed_check_attribution" else original_load(name)
        sleeps = []
        def prevent_unbounded_polling(_):
            sleeps.append(True)
            if len(sleeps) == 5:
                supervisor.journal.publish(directory / "supervisor-stop.json", {"requested": True})
        with patch.object(supervisor, "load", side_effect=load_module), \
             patch.object(supervisor.schedule, "step", side_effect=[initial, {"status": "blocked", "reason": "finished test"}]) as step, \
             patch.object(supervisor.time, "sleep", side_effect=prevent_unbounded_polling):
            supervisor.worker(config, lock)
        self.assertEqual(2, len(seen))
        self.assertEqual(2, step.call_count)
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))
        self.assertEqual("finished test", json.loads((directory / "supervisor-status.json").read_text())["reason"])

    def test_supervisor_stop_and_resume_retains_attribution_observation(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        state_hash, suffix = "c" * 64, "d" * 64
        identifier = "auto-slice-check-attribution-" + state_hash + "-" + suffix
        failed = "auto-gates-" + state_hash + "-retry-1"
        initial = {"status": "running", "stage": "slice-check-attribution", "repo": "api",
                   "check_stage": "gates", "phase_id": identifier, "failed_phase_id": failed,
                   "deadline_at": (datetime.now().astimezone() + timedelta(hours=1)).isoformat()}
        original_load = supervisor.load
        observer = Mock(advance=Mock(return_value={"status": "blocked", "stage": "slice-check-attribution",
                        "phase_id": identifier, "failed_phase_id": failed, "reason": "phase end requires reconciliation",
                        "reconciliation_required": True, "next_action": "inspect-evidence"}))
        def load_module(name):
            return observer if name == "slice_failed_check_attribution" else original_load(name)
        def stop_after_first_step(_):
            supervisor.journal.publish(directory / "supervisor-stop.json", {"requested": True})
        with patch.object(supervisor, "load", side_effect=load_module), \
             patch.object(supervisor.schedule, "step", return_value=initial) as step, \
             patch.object(supervisor.time, "sleep", side_effect=stop_after_first_step):
            supervisor.worker(config, lock)
            stopped = json.loads((directory / "supervisor-status.json").read_text())
            self.assertEqual("stopped", stopped["status"])
            self.assertEqual(identifier, stopped["last_result"]["phase_id"])
            self.assertTrue(stopped["last_result"]["observation_only"])
            (directory / "supervisor-stop.json").unlink()
            supervisor.worker(config, lock)
        self.assertEqual(1, step.call_count)
        self.assertEqual(1, observer.advance.call_count)
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual(("blocked", identifier, "inspect-evidence"),
                         (saved["status"], saved["phase_id"], saved["next_action"]))
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_supervisor_does_not_schedule_when_saved_attribution_identity_is_incomplete(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        previous = {"status": "running", "stage": "slice-check-attribution", "repo": "api",
                    "phase_id": "auto-slice-check-attribution-" + "a" * 64 + "-" + "b" * 64,
                    "observation": {"status": "running"}}
        supervisor.journal.publish(directory / "supervisor-status.json", {"status": "stopped", "last_result": previous})
        with patch.object(supervisor.schedule, "step", side_effect=AssertionError("Unexpected scheduler step")) as step:
            supervisor.worker(config, lock)
        step.assert_not_called()
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual(("uncertain", previous["phase_id"], "observe"),
                         (saved["status"], saved["phase_id"], saved["next_action"]))
        self.assertTrue(saved["reconciliation_required"])
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_supervisor_does_not_schedule_after_attribution_operation_substitution(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        state_hash, suffix = "e" * 64, "f" * 64
        identifier = "auto-slice-check-attribution-" + state_hash + "-" + suffix
        initial = {"status": "running", "stage": "slice-check-attribution", "repo": "api",
                   "check_stage": "pre-review", "phase_id": identifier,
                   "failed_phase_id": "auto-pre-review-" + state_hash,
                   "deadline_at": (datetime.now().astimezone() + timedelta(hours=1)).isoformat()}
        observer = Mock(advance=Mock(return_value={"status": "attributed", "phase_id": "different-operation"}))
        original_load = supervisor.load
        def load_module(name):
            return observer if name == "slice_failed_check_attribution" else original_load(name)
        with patch.object(supervisor, "load", side_effect=load_module), \
             patch.object(supervisor.schedule, "step", return_value=initial) as step, \
             patch.object(supervisor.time, "sleep"):
            supervisor.worker(config, lock)
        step.assert_called_once()
        observer.advance.assert_called_once()
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual(("uncertain", identifier, "observe"),
                         (saved["status"], saved["phase_id"], saved["next_action"]))
        self.assertIn("different operation", saved["reason"])
        self.assertTrue(saved["observation"]["possibly_live"])
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_supervisor_stops_after_attribution_evidence_changes(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        state_hash, suffix = "a" * 64, "b" * 64
        identifier = "auto-slice-check-attribution-" + state_hash + "-" + suffix
        failed = "auto-gates-" + state_hash
        initial = {"status": "running", "stage": "slice-check-attribution", "repo": "api",
                   "check_stage": "gates", "phase_id": identifier, "failed_phase_id": failed,
                   "deadline_at": (datetime.now().astimezone() + timedelta(hours=1)).isoformat()}
        changed = {"status": "uncertain", "phase_id": identifier, "failed_phase_id": failed,
                   "reason": "Original attribution task changed", "reconciliation_required": True,
                   "next_action": "observe", "observation": {"status": "unavailable", "possibly_live": True}}
        observer = Mock(advance=Mock(side_effect=[changed, AssertionError("Must not poll restored evidence")]))
        original_load = supervisor.load
        def load_module(name):
            return observer if name == "slice_failed_check_attribution" else original_load(name)
        with patch.object(supervisor, "load", side_effect=load_module), \
             patch.object(supervisor.schedule, "step", return_value=initial) as step, \
             patch.object(supervisor.time, "sleep"):
            supervisor.worker(config, lock)
        step.assert_called_once()
        observer.advance.assert_called_once()
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("Original attribution task changed", saved["reason"])
        self.assertTrue(saved["reconciliation_required"])
        self.assertEqual(identifier, saved["phase_id"])

    def test_supervisor_keeps_latest_observation_when_the_next_poll_fails(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        state_hash, suffix = "c" * 64, "d" * 64
        identifier = "auto-slice-check-attribution-" + state_hash + "-" + suffix
        failed = "auto-pre-review-" + state_hash
        initial = {"status": "running", "stage": "slice-check-attribution", "repo": "api",
                   "check_stage": "pre-review", "phase_id": identifier, "failed_phase_id": failed,
                   "deadline_at": (datetime.now().astimezone() + timedelta(hours=1)).isoformat()}
        detail = {"status": "running", "process": {"status": "running", "pid": 1234}}
        unresolved = [{"operation": "dependent-check", "observation": {"status": "unavailable"}}]
        running = {"status": "running", "phase_id": identifier, "failed_phase_id": failed,
                   "observation": detail, "unresolved_operations": unresolved}
        observer = Mock(advance=Mock(side_effect=[running, OSError("journal became unavailable")]))
        original_load = supervisor.load
        def load_module(name):
            return observer if name == "slice_failed_check_attribution" else original_load(name)
        with patch.object(supervisor, "load", side_effect=load_module), \
             patch.object(supervisor.schedule, "step", return_value=initial) as step, \
             patch.object(supervisor.time, "sleep"):
            supervisor.worker(config, lock)
        step.assert_called_once()
        self.assertEqual(2, observer.advance.call_count)
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual(detail, saved["previous_observation"])
        self.assertEqual(unresolved, saved["unresolved_operations"])
        self.assertTrue(saved["observation"]["possibly_live"])
        self.assertTrue(saved["reconciliation_required"])

    def test_interrupted_poll_requires_reconciliation_before_restart(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        state_hash, suffix = "e" * 64, "f" * 64
        identifier = "auto-slice-check-attribution-" + state_hash + "-" + suffix
        initial = {"status": "running", "stage": "slice-check-attribution", "repo": "api",
                   "check_stage": "gates", "phase_id": identifier, "failed_phase_id": "auto-gates-" + state_hash,
                   "deadline_at": (datetime.now().astimezone() + timedelta(hours=1)).isoformat()}
        observer = Mock(advance=Mock(side_effect=KeyboardInterrupt))
        original_load = supervisor.load
        def load_module(name):
            return observer if name == "slice_failed_check_attribution" else original_load(name)
        with patch.object(supervisor, "load", side_effect=load_module), \
             patch.object(supervisor.schedule, "step", return_value=initial) as step, \
             patch.object(supervisor.time, "sleep"):
            with self.assertRaises(KeyboardInterrupt):
                supervisor.worker(config, lock)
            marker = json.loads((directory / "supervisor-status.json").read_text())
            self.assertEqual(("uncertain", identifier, "observe"),
                             (marker["status"], marker["phase_id"], marker["next_action"]))
            self.assertTrue(marker["reconciliation_required"])
            supervisor.worker(config, lock)
        step.assert_called_once()
        observer.advance.assert_called_once()
        self.assertIn("interrupted", json.loads((directory / "supervisor-status.json").read_text())["reason"])
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_attribution_dispatch_is_recorded_before_an_interruption(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        state_hash, suffix = "a" * 64, "b" * 64
        identifier, failed = "auto-slice-check-attribution-" + state_hash + "-" + suffix, "auto-gates-" + state_hash
        deadline = (datetime.now().astimezone() + timedelta(hours=1)).isoformat()
        failed_observation = {"status": "finished", "result": {"exit_code": 1}, "binding_status": "verified"}
        def dispatch_then_interrupt(*args, **kwargs):
            kwargs["attribution_dispatch"]("api", "gates", identifier, failed, deadline, failed_observation)
            marker = json.loads((directory / "supervisor-status.json").read_text())
            self.assertEqual(("uncertain", identifier, failed),
                             (marker["status"], marker["phase_id"], marker["failed_phase_id"]))
            self.assertTrue(marker["reconciliation_required"])
            self.assertEqual(failed_observation, marker["failed_check_observation"])
            raise KeyboardInterrupt
        with patch.object(supervisor.schedule, "step", side_effect=dispatch_then_interrupt) as step:
            with self.assertRaises(KeyboardInterrupt):
                supervisor.worker(config, lock)
            supervisor.worker(config, lock)
        step.assert_called_once()
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_dispatch_exception_does_not_consume_controller_retry(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        state_hash, suffix = "c" * 64, "d" * 64
        identifier, failed = "auto-slice-check-attribution-" + state_hash + "-" + suffix, "auto-pre-review-" + state_hash
        def dispatch_then_fail(*args, **kwargs):
            kwargs["attribution_dispatch"]("api", "pre-review", identifier, failed,
                (datetime.now().astimezone() + timedelta(hours=1)).isoformat())
            raise OSError("dispatch handoff unavailable")
        with patch.object(supervisor.schedule, "step", side_effect=dispatch_then_fail) as step, \
             patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        step.assert_called_once()
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual(("uncertain", identifier, "observe"),
                         (saved["status"], saved["phase_id"], saved["next_action"]))
        self.assertIn("dispatch handoff unavailable", saved["reason"])
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_dispatch_marker_fsync_error_does_not_consume_controller_retry(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        state_hash, suffix = "a" * 64, "b" * 64
        identifier, failed = "auto-slice-check-attribution-" + state_hash + "-" + suffix, "auto-gates-" + state_hash
        original_atomic, writes = supervisor.atomic_status, []
        def fail_after_replace(*args, **kwargs):
            original_atomic(*args, **kwargs)
            writes.append(True)
            if len(writes) == 1:
                raise OSError("directory fsync failed")
        def dispatch(*args, **kwargs):
            kwargs["attribution_dispatch"]("api", "gates", identifier, failed,
                (datetime.now().astimezone() + timedelta(hours=1)).isoformat())
            self.fail("Dispatch must not proceed after an uncertain status write")
        with patch.object(supervisor, "atomic_status", side_effect=fail_after_replace), \
             patch.object(supervisor.schedule, "step", side_effect=dispatch) as step, \
             patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        step.assert_called_once()
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual(("uncertain", identifier, "observe"),
                         (saved["status"], saved["phase_id"], saved["next_action"]))
        self.assertIn("fsync", saved["reason"])
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_dispatch_preserves_unconfirmed_failed_check_observation(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        state_hash, suffix = "e" * 64, "f" * 64
        identifier, failed = "auto-slice-check-attribution-" + state_hash + "-" + suffix, "auto-gates-" + state_hash
        observation = {"status": "running", "process": {"status": "running", "pid": 1234}}
        def dispatch_then_observe_check(*args, **kwargs):
            kwargs["attribution_dispatch"]("api", "gates", identifier, failed,
                (datetime.now().astimezone() + timedelta(hours=1)).isoformat())
            return {"status": "uncertain", "stage": "slice-check-attribution", "phase_id": failed,
                    "failed_phase_id": failed, "observation": observation, "reconciliation_required": True}
        with patch.object(supervisor.schedule, "step", side_effect=dispatch_then_observe_check) as step:
            supervisor.worker(config, lock)
        step.assert_called_once()
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual(identifier, saved["phase_id"])
        self.assertEqual({**observation, "operation": failed}, saved["dependency_observation"])
        self.assertEqual(observation, saved["dispatch_observation"]["observation"])
        self.assertEqual(failed, saved["unresolved_operations"][0]["operation"])
        self.assertTrue(saved["reconciliation_required"])
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_guard_status_wrapper_retains_interrupted_attribution(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        state_hash, suffix = "e" * 64, "f" * 64
        identifier = "auto-slice-check-attribution-" + state_hash + "-" + suffix
        marker = {"status": "uncertain", "stage": "slice-check-attribution", "repo": "api",
                  "phase_id": identifier, "failed_phase_id": "auto-gates-" + state_hash,
                  "observation_only": True, "reconciliation_required": True, "next_action": "observe",
                  "reason": "Attribution observation was interrupted"}
        wrapped = {"status": "blocked", "reason": "Controller restart failed", "last_result": marker}
        supervisor.journal.publish(directory / "supervisor-status.json", wrapped)
        (directory / "supervisor.lock").chmod(0o600)
        with patch.object(supervisor, "verify_controller_lock"), \
             patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertTrue(refused["reconciliation_required"])
        self.assertEqual(marker, supervisor.journal.unresolved_attribution_status(refused))
        with patch.object(supervisor.schedule, "step", side_effect=AssertionError("Unexpected scheduler step")) as step:
            supervisor.worker(config, lock)
        step.assert_not_called()
        self.assertEqual(marker, json.loads((directory / "supervisor-status.json").read_text()))

    def test_controller_restart_does_not_discard_running_attribution(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        state_hash, suffix = "c" * 64, "d" * 64
        identifier = "auto-slice-check-attribution-" + state_hash + "-" + suffix
        running = {"status": "running", "stage": "slice-check-attribution", "repo": "api",
                   "phase_id": identifier, "failed_phase_id": "auto-gates-" + state_hash,
                   "observation_only": True, "deadline_at": (datetime.now().astimezone() + timedelta(hours=1)).isoformat()}
        supervisor.journal.publish(directory / "supervisor-status.json", running)
        with supervisor.workflow.state.open_directory(directory) as parent:
            recorded = supervisor.retain_unresolved_attribution(parent, {"status": "running", "stage": "controller-recovery"})
            self.assertTrue(recorded["reconciliation_required"])
            supervisor.atomic_status(parent, directory, Path(self.contract), recorded)
        with patch.object(supervisor.schedule, "step", side_effect=AssertionError("Unexpected scheduler step")) as step:
            supervisor.worker(config, lock)
        step.assert_not_called()
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual(("uncertain", identifier, "observe"),
                         (saved["status"], saved["phase_id"], saved["next_action"]))
        self.assertIn("Interrupted", saved["reason"])

    def test_public_start_refuses_stopped_attribution_without_original_policy_binding(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        state_hash, suffix = "e" * 64, "f" * 64
        identifier = "auto-slice-check-attribution-" + state_hash + "-" + suffix
        prior = {"status": "running", "stage": "slice-check-attribution", "repo": "api",
                 "phase_id": identifier, "failed_phase_id": "auto-gates-" + state_hash,
                 "observation_only": True, "deadline_at": (datetime.now().astimezone() + timedelta(hours=1)).isoformat()}
        supervisor.journal.publish(directory / "supervisor-status.json", {"status": "stopped", "last_result": prior})
        (directory / "supervisor.lock").chmod(0o600)
        with patch.object(supervisor, "verify_controller_lock"), \
             patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertTrue(refused["reconciliation_required"])
        self.assertIn("original controller policy", refused["reason"])

    @unittest.expectedFailure
    def test_public_start_detects_live_attribution_without_a_status_marker(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        identifier = "auto-slice-check-attribution-" + "a" * 64 + "-" + "b" * 64
        (directory / (identifier + "-task.json")).write_text("{}")
        (directory / "supervisor.lock").chmod(0o600)
        with patch.object(supervisor, "verify_controller_lock"), \
             patch.object(supervisor.journal, "inspect_current", side_effect=AssertionError("Unbound operation opened")) as inspect, \
             patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        inspect.assert_not_called()
        self.assertEqual(("uncertain", "observe"), (refused["status"], refused["next_action"]))
        self.assertTrue(refused["reconciliation_required"])
        self.assertEqual(identifier, refused["unresolved_operations"][0]["operation"])
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_failed_check_observation_does_not_replace_attribution_observation(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        state_hash, suffix = "a" * 64, "b" * 64
        identifier = "auto-slice-check-attribution-" + state_hash + "-" + suffix
        failed = "auto-gates-" + state_hash
        initial = {"status": "running", "stage": "slice-check-attribution", "repo": "api",
                   "check_stage": "gates", "phase_id": identifier, "failed_phase_id": failed,
                   "deadline_at": (datetime.now().astimezone() + timedelta(hours=1)).isoformat()}
        attribution_detail = {"status": "running", "process": {"status": "running", "pid": 1234}}
        failed_detail = {"status": "running", "operation": failed, "process": {"status": "running", "pid": 5678}}
        running = {"status": "running", "phase_id": identifier, "failed_phase_id": failed,
                   "observation": attribution_detail}
        uncertain = {"status": "uncertain", "phase_id": identifier, "failed_phase_id": failed,
                     "reconciliation_required": True, "next_action": "observe", "observation": failed_detail}
        observer = Mock(advance=Mock(side_effect=[running, uncertain]))
        original_load = supervisor.load
        def load_module(name):
            return observer if name == "slice_failed_check_attribution" else original_load(name)
        with patch.object(supervisor, "load", side_effect=load_module), \
             patch.object(supervisor.schedule, "step", return_value=initial) as step, \
             patch.object(supervisor.time, "sleep"):
            supervisor.worker(config, lock)
        step.assert_called_once()
        self.assertEqual(2, observer.advance.call_count)
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual(attribution_detail, saved["previous_observation"])
        self.assertEqual(failed_detail, saved["dependency_observation"])
        self.assertTrue(saved["observation"]["possibly_live"])

    def test_expired_attribution_is_retained_without_a_new_operation(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        state_hash, suffix = "a" * 64, "b" * 64
        identifier = "auto-slice-check-attribution-" + state_hash + "-" + suffix
        initial = {"status": "running", "stage": "slice-check-attribution", "repo": "api",
                   "check_stage": "gates", "phase_id": identifier, "failed_phase_id": "auto-gates-" + state_hash,
                   "deadline_at": (datetime.now().astimezone() - timedelta(seconds=1)).isoformat()}
        with patch.object(supervisor.schedule, "step", return_value=initial) as step, \
             patch.object(supervisor.time, "sleep", side_effect=AssertionError("Must not poll after deadline")):
            supervisor.worker(config, lock)
        step.assert_called_once()
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual(("uncertain", identifier, "observe"),
                         (saved["status"], saved["phase_id"], saved["next_action"]))
        self.assertIn("deadline", saved["reason"])
        self.assertTrue(saved["reconciliation_required"])
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_restart_does_not_observe_without_original_deadline(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        state_hash, suffix = "c" * 64, "d" * 64
        identifier = "auto-slice-check-attribution-" + state_hash + "-" + suffix
        previous = {"status": "running", "stage": "slice-check-attribution", "repo": "api",
                    "check_stage": "gates", "phase_id": identifier, "failed_phase_id": "auto-gates-" + state_hash,
                    "observation_only": True}
        supervisor.journal.publish(directory / "supervisor-status.json", {"status": "stopped", "last_result": previous})
        with patch.object(supervisor.schedule, "step", side_effect=AssertionError("Unexpected scheduler step")) as step, \
             patch.object(supervisor, "load", side_effect=AssertionError("Unexpected observation")) as load:
            supervisor.worker(config, lock)
        step.assert_not_called()
        load.assert_not_called()
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual(("uncertain", identifier, "observe"),
                         (saved["status"], saved["phase_id"], saved["next_action"]))
        self.assertIn("deadline", saved["reason"])

    def test_attribution_observer_stops_when_helper_import_policy_cannot_be_audited(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        state_hash, suffix = "e" * 64, "f" * 64
        identifier = "auto-slice-check-attribution-" + state_hash + "-" + suffix
        initial = {"status": "running", "stage": "slice-check-attribution", "repo": "api",
                   "check_stage": "gates", "phase_id": identifier, "failed_phase_id": "auto-gates-" + state_hash,
                   "deadline_at": (datetime.now().astimezone() + timedelta(hours=1)).isoformat()}
        sleeps = []
        def prevent_unbounded_polling(_):
            sleeps.append(True)
            if len(sleeps) == 5:
                supervisor.journal.publish(directory / "supervisor-stop.json", {"requested": True})
        with patch.object(supervisor.schedule, "step", return_value=initial) as step, \
             patch.object(supervisor, "load", side_effect=AssertionError("Unexpected helper import")) as load, \
             patch.object(supervisor.time, "sleep", side_effect=prevent_unbounded_polling):
            supervisor.worker(config, lock, inherited_policy=((str(self.project), ("private",)),))
        step.assert_called_once()
        load.assert_not_called()
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual(("uncertain", identifier, "observe"),
                         (saved["status"], saved["phase_id"], saved["next_action"]))
        self.assertIn("read_excludes", saved["reason"])
        self.assertTrue(saved["observation"]["possibly_live"])

    def test_attribution_preserves_unverified_worker_observation(self):
        attribution = schedule.load("slice_failed_check_attribution")
        context = {"state_sha256": "a" * 64, "phase_id": "failed-check", "failure_paths": {},
                   "failed_result_sha256": "b" * 64}
        observation = {"status": "uncertain", "binding_status": "unverified", "reason": "binding changed",
                       "observation": {"status": "running", "process": {"status": "running"}}}
        no_process = {"status": "uncertain", "reason": "Worker outcome is unconfirmed"}
        nested_unknown = {"status": "uncertain", "process": {"status": "exited"}, "observation": no_process}
        running_outer = {"status": "running", "observation": {"status": "finished"}}
        with patch.object(attribution, "prepare", return_value=(context, None)), \
             patch.object(attribution, "confirmed_failed_check"), patch.object(attribution, "prompt", return_value="task"), \
             patch.object(attribution.runtime, "guard"), patch.object(attribution.workflow, "guarded_exists", return_value=False), \
             patch.object(attribution.phase, "artifact_exists", side_effect=[False, True] * 7), \
             patch.object(attribution.phase, "start", side_effect=AssertionError("Unexpected attribution worker")), \
             patch.object(attribution.phase.agent_operation, "inspect", side_effect=[observation, no_process, nested_unknown, running_outer, {"status": "absent"}, OSError("journal unavailable"), {"status": []}]):
            result = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                         kind="gates", verify_models=False)
            unknown = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                          kind="gates", verify_models=False)
            conflicting = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                              kind="gates", verify_models=False)
            live = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                       kind="gates", verify_models=False)
            absent = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                         kind="gates", verify_models=False)
            inaccessible = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                               kind="gates", verify_models=False)
            malformed = attribution.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                            kind="gates", verify_models=False)
        self.assertEqual({**observation, "possibly_live": True}, result["observation"])
        self.assertEqual(("api", "gates", "observe"), (result["repo"], result["check_stage"], result["next_action"]))
        self.assertTrue(result["reconciliation_required"])
        self.assertEqual("observe", unknown["next_action"])
        self.assertEqual("observe", conflicting["next_action"])
        self.assertEqual("observe", live["next_action"])
        self.assertEqual(("uncertain", "api", "gates", "observe"),
                         (absent["status"], absent["repo"], absent["check_stage"], absent["next_action"]))
        self.assertTrue(absent["reconciliation_required"])
        diagnosed = supervisor.load("status_diagnosis").attach(absent)["diagnosis"]
        self.assertEqual(absent["phase_id"], diagnosed["active_operations"][0]["operation"])
        self.assertEqual(("uncertain", "observe", "journal unavailable"),
                         (inaccessible["status"], inaccessible["next_action"], inaccessible["observation"]["reason"]))
        self.assertEqual(("uncertain", "observe", "Invalid attribution worker observation"),
                         (malformed["status"], malformed["next_action"], malformed["observation"]["reason"]))
        directory, config, lock = self.controller_recovery_fixture(2)
        with patch.object(supervisor.schedule, "step", return_value=inaccessible):
            supervisor.worker(config, lock)
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual(("observe", inaccessible["observation"]),
                         (saved["next_action"], saved["observation"]))
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_supervisor_stops_before_first_scheduler_step(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        lock_path, control_path = directory / "supervisor.lock", directory / "supervisor-control.lock"
        lock_path.touch()
        control_path.touch()
        control_path.chmod(0o600)
        lock = os.open(lock_path, os.O_RDWR)
        self.addCleanup(os.close, lock)
        config = {"contract_path": self.contract, "contract_sha256": workflow.sha(self.contract),
                  "project_root": str(self.project), "host": "codex", "executable": str(self.executable),
                  "control_device": control_path.stat().st_dev, "control_inode": control_path.stat().st_ino}
        supervisor.journal.publish(directory / "supervisor-config.json", config)
        supervisor.journal.publish(directory / "supervisor-stop.json", {"requested": True})
        with patch.object(supervisor.schedule, "step") as step:
            supervisor.worker(config, lock)
            step.assert_not_called()
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("stopped", saved["status"])

    def test_controller_retries_transient_exceptions_without_fabricating_success(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        responses = [OSError("temporary IO failure"), OSError("temporary IO failure"), {"status": "completed"}]
        with patch.object(supervisor.schedule, "step", side_effect=responses) as step, \
             patch.object(supervisor.time, "sleep"), patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        self.assertEqual(3, step.call_count)
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("completed", saved["status"])
        attempts = sorted((directory / "controller-recovery").glob("*/attempt-*.json"))
        self.assertEqual(2, len(attempts))
        first, second = [json.loads(path.read_text()) for path in attempts]
        self.assertEqual(workflow.sha(attempts[0]), second["previous_sha256"])
        self.assertEqual(first["anchor_sha256"], second["anchor_sha256"])
        self.assertFalse(workflow.history(self.run / "api"))

    def test_controller_exception_budget_survives_restart(self):
        directory, config, lock = self.controller_recovery_fixture(1)
        with patch.object(supervisor.schedule, "step", side_effect=ValueError("persistent issue")) as step, \
             patch.object(supervisor.time, "sleep"), patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
            self.assertEqual(2, step.call_count)
            supervisor.worker(config, lock)
            self.assertEqual(3, step.call_count)
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("blocked", saved["status"])
        self.assertEqual("persistent issue", saved["reason"])
        self.assertEqual(1, saved["controller_retries_used"])
        self.assertEqual(1, saved["controller_retries_limit"])
        self.assertEqual(3, len(list((directory / "controller-recovery").glob("*/attempt-*.json"))))

    def test_controller_does_not_retry_reported_substantive_blocker(self):
        directory, config, lock = self.controller_recovery_fixture(3)
        with patch.object(supervisor.schedule, "step", return_value={"status": "blocked", "reason": "missing permission"}) as step:
            supervisor.worker(config, lock)
        self.assertEqual(1, step.call_count)
        self.assertFalse((directory / "controller-recovery").exists())
        self.assertEqual("missing permission", json.loads((directory / "supervisor-status.json").read_text())["reason"])

    def test_controller_retry_budget_moves_only_after_durable_lifecycle_progress(self):
        directory, config, lock = self.controller_recovery_fixture(1)
        calls = []
        def step(*_args, **_kwargs):
            calls.append(None)
            if len(calls) in {1, 3}:
                raise OSError("temporary IO failure")
            if len(calls) == 2:
                self.ready()
                return {"status": "running"}
            return {"status": "blocked", "reason": "test stop"}
        with patch.object(supervisor.schedule, "step", side_effect=step), \
             patch.object(supervisor.time, "sleep"), patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        self.assertEqual(4, len(calls))
        attempts = list((directory / "controller-recovery").glob("*/attempt-1.json"))
        self.assertEqual(2, len(attempts))
        self.assertEqual("ready", workflow.history(self.run / "api")[-1][2]["status"])

    def test_controller_source_drift_does_not_reset_retry_budget(self):
        directory, config, lock = self.controller_recovery_fixture(1)
        calls = []
        def step(*_args, **_kwargs):
            calls.append(None)
            if len(calls) == 2:
                self.source.write_text("unrelated work\n")
            raise OSError("temporary IO failure")
        with patch.object(supervisor.schedule, "step", side_effect=step), \
             patch.object(supervisor.time, "sleep"), patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        self.assertEqual(2, len(calls))
        self.assertEqual("unrelated work\n", self.source.read_text())
        self.assertEqual("blocked", json.loads((directory / "supervisor-status.json").read_text())["status"])

    def test_controller_changing_exception_reason_does_not_reset_budget(self):
        directory, config, lock = self.controller_recovery_fixture(1)
        with patch.object(supervisor.schedule, "step", side_effect=[OSError("first issue"), ValueError("different issue")]) as step, \
             patch.object(supervisor.time, "sleep"), patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        self.assertEqual(2, step.call_count)
        result = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("blocked", result["status"])
        self.assertEqual("different issue", result["reason"])
        self.assertEqual(1, result["controller_retries_used"])

    def test_controller_recovery_preserves_interrupted_publication_temporary(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        responses = [OSError("temporary IO failure"), {"status": "blocked", "reason": "test stop"}]
        with patch.object(supervisor.schedule, "step", side_effect=responses), \
             patch.object(supervisor.time, "sleep"), patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        recovery = next((directory / "controller-recovery").iterdir())
        temporary = recovery / (".operation-" + "a" * 32 + ".tmp")
        temporary.write_bytes(b"preserve")
        with patch.object(supervisor.schedule, "step", side_effect=responses), \
             patch.object(supervisor.time, "sleep"), patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        self.assertEqual(b"preserve", temporary.read_bytes())
        self.assertEqual(2, len(list(recovery.glob("attempt-*.json"))))

    def test_controller_recovery_does_not_follow_symlinked_history(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        outside = self.root / "outside-recovery"
        outside.mkdir()
        (outside / "user-file").write_text("preserve")
        (directory / "controller-recovery").symlink_to(outside, target_is_directory=True)
        with patch.object(supervisor.schedule, "step", side_effect=OSError("temporary IO failure")), \
             patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        result = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("blocked", result["status"])
        self.assertIn("recovery_error", result)
        self.assertEqual("preserve", (outside / "user-file").read_text())
        self.assertEqual(["user-file"], [item.name for item in outside.iterdir()])

    def test_controller_recovery_respects_inherited_read_exclusion(self):
        self.c["inherited_read_policy"] = {"repo_paths": {"workspace": str(self.root)},
                                            "read_excludes": {"workspace": ["run-1/operations/controller-recovery"]}}
        directory, config, lock = self.controller_recovery_fixture(2)
        excluded = directory / "controller-recovery"
        excluded.mkdir()
        (excluded / "private").write_text("preserve")
        with patch.object(supervisor.schedule, "step", side_effect=OSError("temporary IO failure")), \
             patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        result = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("blocked", result["status"])
        self.assertIn("read_excludes", result["recovery_error"])
        self.assertEqual("preserve", (excluded / "private").read_text())
        self.assertEqual(["private"], [item.name for item in excluded.iterdir()])

    def test_controller_recovery_rejects_rewritten_attempt_history(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        responses = [OSError("first"), OSError("second"), {"status": "blocked", "reason": "test stop"}]
        with patch.object(supervisor.schedule, "step", side_effect=responses), \
             patch.object(supervisor.time, "sleep"), patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        attempts = sorted((directory / "controller-recovery").glob("*/attempt-*.json"))
        self.assertEqual(2, len(attempts))
        changed = json.loads(attempts[0].read_text())
        changed["message"] = "rewritten"
        attempts[0].write_text(json.dumps(changed))
        with patch.object(supervisor.schedule, "step", side_effect=OSError("third")), \
             patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        result = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("blocked", result["status"])
        self.assertIn("history changed", result["recovery_error"])
        self.assertEqual(2, len(list((directory / "controller-recovery").glob("*/attempt-*.json"))))

    def test_controller_recovery_rejects_contract_change_during_state_observation(self):
        directory, config, _ = self.controller_recovery_fixture(2)
        recovery = supervisor.load("controller_recovery")
        def mutate(*_args, **_kwargs):
            Path(self.contract).write_text("{}")
            raise OSError("read interrupted")
        with patch.object(supervisor.workflow, "contract", side_effect=mutate):
            with self.assertRaisesRegex(ValueError, "contract changed"):
                recovery.record(self.contract, config["contract_sha256"], OSError("transient"),
                                workflow=supervisor.workflow, journal=supervisor.journal, runtime=supervisor.runtime)
        self.assertFalse((directory / "controller-recovery").exists())

    def test_planner_rejoins_one_read_only_operation_and_binds_its_result(self):
        repositories = [{"id": "api", "path": str(self.repo)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        context = planner.context_module.build(self.project, "fix", "Fix original scenario", repositories, policy)
        proposal = context["proposal_skeleton"]
        counter = self.project / "planner-counter"
        self.response.write_text(json.dumps(proposal))
        self.executable.write_text('#!' + sys.executable + '\nimport json,pathlib,sys,time\nsys.stdin.read()\n'
            'p=pathlib.Path(' + repr(str(counter)) + '); p.write_text(p.read_text()+"x" if p.exists() else "x")\n'
            'time.sleep(.2)\nanswer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
            'for e in [{"type":"thread.started","thread_id":"planner-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed"}]: print(json.dumps(e))\n')
        args = (self.project, context, "codex", str(self.executable))
        role = self.project / ".codex/agents/plan-checker.toml"
        expected_role = role.read_text()
        role.write_text('name = "plan-checker"\ndeveloper_instructions = "Outdated"\n')
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            result = planner.advance(*args)
            if result["status"] != "running":
                break
            time.sleep(.05)
        self.assertEqual("proposed", result["status"], result)
        self.assertEqual(expected_role, role.read_text())
        self.assertEqual(("planner-id", proposal), (result["session_id"], result["proposal"]))
        self.assertEqual(proposal, json.loads(Path(result["proposal_path"]).read_text()))
        self.assertEqual(result, planner.advance(*args))
        self.assertEqual("x", counter.read_text())
        self.assertFalse((self.project / "plans/.fix-runs").exists())
        cli = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "propose",
               "--workflow", "fix", "--request", "Fix original scenario", "--repositories", json.dumps(repositories),
               "--read-policy", json.dumps(policy), "--host", "codex", "--executable", str(self.executable)]
        observed = subprocess.run(cli, cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, observed.returncode, observed.stderr)
        self.assertEqual(result, json.loads(observed.stdout))
        self.assertEqual("x", counter.read_text())

    def test_planner_bounds_technical_retries_and_preserves_attempts(self):
        repositories = [{"id": "api", "path": str(self.repo)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        context = planner.context_module.build(self.project, "fix", "Fix original scenario", repositories, policy)
        counter = self.project / "planner-counter"
        self.executable.write_text('#!' + sys.executable + '\nimport pathlib,sys\nsys.stdin.read()\n'
            'p=pathlib.Path(' + repr(str(counter)) + '); p.write_text(p.read_text()+"x" if p.exists() else "x")\n'
            'sys.exit(1)\n')
        args = (self.project, context, "codex", str(self.executable))
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            result = planner.advance(*args)
            if result["status"] != "running":
                break
            time.sleep(.05)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Planner technical retry limit reached", result["reason"])
        self.assertEqual("Planner process failed", result["last_failure"])
        self.assertEqual(result, planner.advance(*args))
        self.assertEqual("xxxx", counter.read_text())

    def test_planner_bounds_worker_failures_before_intent(self):
        repositories = [{"id": "api", "path": str(self.repo)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        context = planner.context_module.build(self.project, "fix", "Fix original scenario", repositories, policy)
        args = (self.project, context, "codex", str(self.executable))

        def failed_worker(directory, identifier, *args, **kwargs):
            (directory / (identifier + "-worker-stderr")).write_text("failed to acquire lock")
            return None

        with patch.object(planner.journal, "start_worker", side_effect=failed_worker) as launch:
            for _ in range(5):
                result = planner.advance(*args)
                if result["status"] == "blocked":
                    break
        self.assertEqual("blocked", result["status"])
        self.assertIn("before recording", result["last_failure"])
        self.assertEqual(4, launch.call_count)

    def test_planner_refuses_changed_plan_before_dispatch(self):
        repositories = [{"id": "api", "path": str(self.repo)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        plan = self.project / "plan.md"
        plan.write_text("Approved behavior\n")
        context = planner.context_module.build(self.project, "ship", "Implement plan", repositories, policy,
                                               plan_path=str(plan))
        plan.write_text("Different behavior\n")
        with self.assertRaisesRegex(ValueError, "no longer matches"):
            planner.advance(self.project, context, "codex", str(self.executable))
        self.assertFalse((self.project / "plans/.proposal-operations").exists())

    def test_planner_retries_technical_failure_but_not_explicit_blocker(self):
        repositories = [{"id": "api", "path": str(self.repo)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        context = planner.context_module.build(self.project, "fix", "Fix original scenario", repositories, policy)
        counter = self.project / "planner-counter"
        self.executable.write_text('#!' + sys.executable + '\nimport json,pathlib,sys\nsys.stdin.read()\n'
            'p=pathlib.Path(' + repr(str(counter)) + '); p.write_text(p.read_text()+"x" if p.exists() else "x")\n'
            'if len(p.read_text()) == 1: sys.exit(1)\n'
            'answer=json.dumps({"status":"blocked","reason":"Missing environment"})\n'
            'for e in [{"type":"thread.started","thread_id":"planner-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed"}]: print(json.dumps(e))\n')
        args = (self.project, context, "codex", str(self.executable))
        limit = time.monotonic() + 40
        while time.monotonic() < limit:
            result = planner.advance(*args)
            if result["status"] != "running":
                break
            time.sleep(.05)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Missing environment", result["reason"])
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual(result, planner.advance(*args))
        self.assertEqual("xx", counter.read_text())

    def test_planner_retries_malformed_agent_output_and_keeps_original_attempt(self):
        repositories = [{"id": "api", "path": str(self.repo)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        context = planner.context_module.build(self.project, "fix", "Fix original scenario", repositories, policy)
        counter = self.project / "planner-counter"
        proposal = context["proposal_skeleton"]
        self.executable.write_text('#!' + sys.executable + '\nimport json,pathlib,sys\nsys.stdin.read()\n'
            'p=pathlib.Path(' + repr(str(counter)) + '); p.write_text(p.read_text()+"x" if p.exists() else "x")\n'
            'answer="not json" if len(p.read_text()) == 1 else ' + repr(json.dumps(proposal)) + '\n'
            'for e in [{"type":"thread.started","thread_id":"planner-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed"}]: print(json.dumps(e))\n')
        args = (self.project, context, "codex", str(self.executable))
        limit = time.monotonic() + 40
        while time.monotonic() < limit:
            result = planner.advance(*args)
            if result["status"] != "running":
                break
            time.sleep(.05)
        self.assertEqual("proposed", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("xx", counter.read_text())
        self.assertTrue((Path(result["operation_dir"]) / "proposal-result.json").exists())
        self.assertTrue((Path(result["operation_dir"]) / "proposal-retry-1-result.json").exists())

    def test_auto_step_rejects_missing_authorization_before_planner_dispatch(self):
        run = self.project / "plans/.fix-runs/automatic"
        args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto-step",
                "--workflow", "fix", "--run-dir", str(run), "--request", "Fix scenario",
                "--authorization", " ", "--approved-at", (self.now - timedelta(minutes=1)).isoformat(),
                "--repositories", json.dumps([{"id": "api", "path": str(self.repo)}]),
                "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--host", "codex", "--executable", str(self.executable)]
        result = subprocess.run(args, cwd=self.project, capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("authorization", json.loads(result.stderr)["reason"])
        self.assertFalse((self.project / "plans/.proposal-operations").exists())
        self.assertFalse(run.exists())

    def test_auto_does_not_retry_failed_bootstrap_with_unknown_controller(self):
        run = self.project / "plans/.fix-runs/automatic"
        args = (self.project, "fix", run, "Fix original scenario", "Run autonomously",
                (self.now - timedelta(minutes=1)).isoformat(), [{"id": "api", "path": str(self.repo)}],
                {"read_excludes": {}, "inherited_read_policy": None}, "codex", str(self.executable))
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            initial = bootstrap.advance(*args)
        directory = Path(initial["bootstrap_dir"])
        config = json.loads((directory / "bootstrap-config.json").read_text())
        payload = json.dumps(config, sort_keys=True, ensure_ascii=True)
        observed = {"status": "finished", "intent": {
            "argv": [sys.executable, "-I", "-B", str(Path(bootstrap.__file__).resolve()), "--worker"],
            "cwd": str(self.project), "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(),
            "locks": bootstrap.journal.repository_locks.paths([str(self.project)], write=False),
            "policy_contract": None, "deadline": config["bootstrap_deadline_at"]}, "result": {"exit_code": -9}}
        with patch.object(bootstrap.journal, "inspect", side_effect=lambda _, name: observed if name == "bootstrap-1" else {"status": "absent"}), \
             patch.object(bootstrap.journal, "start_worker", side_effect=AssertionError("unexpected retry")):
            result = bootstrap.advance(*args)
        self.assertEqual("uncertain", result["status"], result)
        self.assertEqual("bootstrap-1", result["unresolved_operations"][0]["operation"])
        self.assertTrue(result["reconciliation_required"])

    def test_auto_bootstrap_deadline_does_not_reset_on_reentry(self):
        run = self.project / "plans/.fix-runs/automatic"
        args = (self.project, "fix", run, "Fix original scenario", "Run autonomously",
                (self.now - timedelta(minutes=1)).isoformat(), [{"id": "api", "path": str(self.repo)}],
                {"read_excludes": {}, "inherited_read_policy": None}, "codex", str(self.executable))

        class FakeClock(datetime):
            current = self.now

            @classmethod
            def now(cls, tz=None):
                return cls.current

        with patch.object(bootstrap, "datetime", FakeClock), \
             patch.object(bootstrap.journal, "start_worker", return_value=None) as launch:
            first = bootstrap.advance(*args)
            self.assertEqual("running", first["status"])
            FakeClock.current = self.now + timedelta(days=2)
            second = bootstrap.advance(*args)
        self.assertEqual("blocked", second["status"])
        self.assertEqual("Autonomous bootstrap deadline reached", second["reason"])
        self.assertEqual(1, launch.call_count)

    def test_auto_changed_plan_does_not_create_new_bootstrap(self):
        run = self.project / "plans/.ship-runs/automatic"
        plan = self.project / "plan.md"
        plan.write_text("Original approved plan\n")
        args = (self.project, "ship", run, "Implement plan", "Run autonomously",
                (self.now - timedelta(minutes=1)).isoformat(), [{"id": "api", "path": str(self.repo)}],
                {"read_excludes": {}, "inherited_read_policy": None}, "codex", str(self.executable))
        with patch.object(bootstrap.journal, "start_worker", return_value=None) as launch:
            first = bootstrap.advance(*args, plan_path=str(plan))
            self.assertEqual("running", first["status"])
            plan.write_text("Changed plan\n")
            with self.assertRaisesRegex(ValueError, "differs from the original input"):
                bootstrap.advance(*args, plan_path=str(plan))
            observed = bootstrap.status(self.project, first["bootstrap_dir"], args[6], args[7])
            self.assertEqual("interrupted", observed["status"], observed)
            (Path(first["bootstrap_dir"]) / "bootstrap-1-worker-stderr").write_text("failed to acquire lock")
            observed = bootstrap.status(self.project, first["bootstrap_dir"], args[6], args[7])
            self.assertEqual("uncertain", observed["status"], observed)
            self.assertIn("reconciliation", observed["reason"])
            self.assertEqual("bootstrap-1", observed["phase_id"])
            self.assertEqual(str(Path(first["bootstrap_dir"]) / "bootstrap-1-worker-stderr"), observed["diagnostic_path"])
            plan.write_text("Original approved plan\n")
            directory = Path(first["bootstrap_dir"])
            before = {path.relative_to(directory): path.read_bytes() for path in directory.rglob("*") if path.is_file()}
            rejoined = bootstrap.advance(*args, plan_path=str(plan))
            self.assertEqual("uncertain", rejoined["status"], rejoined)
            self.assertEqual("bootstrap-1", rejoined["phase_id"])
            after = {path.relative_to(directory): path.read_bytes() for path in directory.rglob("*") if path.is_file()}
            self.assertEqual(before, after)
            with self.assertRaisesRegex(ValueError, "policy"):
                bootstrap.status(self.project, first["bootstrap_dir"], args[6],
                                 {"read_excludes": {"api": ["private"]}, "inherited_read_policy": None})
        group = self.project / "plans/.bootstrap-operations"
        self.assertEqual(1, len(list(group.iterdir())))
        self.assertEqual(1, launch.call_count)

    def test_auto_rejoins_legacy_bootstrap_identity(self):
        run = self.project / "plans/.fix-runs/automatic"
        repositories = [{"id": "api", "path": str(self.repo)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        request = "Fix original scenario"
        context = bootstrap.planner.context_module.build(self.project, "fix", request, repositories, policy)
        old_identity = bootstrap.state.digest({"project": str(self.project), "context": context})
        old = self.project / "plans/.bootstrap-operations" / old_identity
        old.mkdir(parents=True)
        config = {"schema_version": 1, "project": str(self.project), "workflow": "fix", "run_dir": str(run),
                  "request": request, "authorization": "Run autonomously", "approved_at": self.now.isoformat(),
                  "repositories": repositories, "read_policy": policy, "plan_path": None,
                  "context_sha256": bootstrap.state.digest(context), "host": "codex", "executable": str(self.executable)}
        bootstrap.journal.publish(old / "bootstrap-config.json", config)
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            result = bootstrap.advance(self.project, "fix", run, request, "Run autonomously", self.now.isoformat(),
                                       repositories, policy, "codex", str(self.executable))
        self.assertEqual(str(old), result["bootstrap_dir"])
        self.assertEqual([old], list(old.parent.iterdir()))

    def test_auto_does_not_duplicate_bootstrap_through_repository_or_plan_alias(self):
        run = self.project / "plans/.ship-runs/automatic"
        plan = self.project / "plan.md"
        plan.write_text("Approved plan\n")
        repo_alias = self.project / "repo-alias"
        repo_alias.symlink_to(self.repo, target_is_directory=True)
        plan_alias = self.root / "project-alias"
        plan_alias.symlink_to(self.project, target_is_directory=True)
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        common = (self.project, "ship", run, "Implement plan", "Run autonomously",
                  (self.now - timedelta(minutes=1)).isoformat())
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*common, [{"id": "api", "path": str(self.repo)}], policy,
                                      "codex", str(self.executable), plan_path=str(plan))
            again = bootstrap.advance(*common, [{"id": "api", "path": str(repo_alias)}], policy,
                                      "codex", str(self.executable), plan_path=str(plan_alias / "plan.md"))
        self.assertEqual(first["bootstrap_dir"], again["bootstrap_dir"])
        self.assertEqual(1, len(list((self.project / "plans/.bootstrap-operations").iterdir())))

    def test_auto_bounds_contract_revisions_without_creating_a_run(self):
        run = self.project / "plans/.fix-runs/invalid-proposal"
        config = {"workflow": "fix", "run_dir": str(run), "request": "Fix scenario", "authorization": "Run",
                  "approved_at": self.now.isoformat(), "repositories": [{"id": "api", "path": str(self.repo)}],
                  "read_policy": {"read_excludes": {}, "inherited_read_policy": None}, "host": "codex",
                  "executable": str(self.executable), "plan_path": None, "project": str(self.project)}
        context = bootstrap.planner.context_module.build(self.project, "fix", config["request"],
                                                          config["repositories"], config["read_policy"])
        config["context_sha256"] = bootstrap.state.digest(context)
        revisions = []
        retry_limits = []

        class InvalidRunner:
            @staticmethod
            def main(argv, *, prepared_callback=None):
                revision = int(argv[argv.index("--proposal-revision") + 1])
                revisions.append(revision)
                retry_limits.append(int(argv[argv.index("--proposal-retry-limit") + 1]))
                if revision:
                    feedback = json.loads(argv[argv.index("--proposal-feedback") + 1])
                    self.assertEqual("Missing environment", feedback["reason"])
                return {"status": "revise", "stage": "proposal", "reason": "Missing environment",
                        "previous_proposal": {"schema_version": 1}, "validation_path": "/validation",
                        "technical_retries_used": 1 if revision == 0 else 0}

        with patch.object(bootstrap, "load", return_value=InvalidRunner):
            result = bootstrap.worker(config)
        self.assertEqual([0, 1, 2, 3], revisions)
        self.assertEqual([3, 2, 2, 2], retry_limits)
        self.assertEqual("Proposal revision limit reached", result["reason"])
        self.assertFalse(run.exists())

    def test_bootstrap_retries_unexpected_errors_without_fabricating_success(self):
        run, directory, config = self.bootstrap_recovery_fixture()
        calls = []
        class Runner:
            @staticmethod
            def main(_argv, *, prepared_callback=None):
                calls.append(None)
                if len(calls) <= 2:
                    raise OSError("temporary IO failure")
                return {"status": "blocked", "stage": "proposal", "reason": "missing permission"}
        original_load = bootstrap.load
        def load_module(name, path=None):
            return Runner if name == "runner" else original_load(name, path)
        with patch.object(bootstrap, "load", side_effect=load_module), patch.object(bootstrap.time, "sleep"):
            result = bootstrap.worker(config)
        self.assertEqual("blocked", result["status"])
        self.assertEqual("missing permission", result["reason"])
        self.assertEqual(3, len(calls))
        attempts = sorted((directory / "recovery").glob("*/attempt-*.json"))
        self.assertEqual(2, len(attempts))
        self.assertEqual(workflow.sha(attempts[0]), json.loads(attempts[1].read_text())["previous_sha256"])
        self.assertFalse(run.exists())

    def test_bootstrap_retry_preserves_revision_feedback_and_original_authorization(self):
        run, directory, config = self.bootstrap_recovery_fixture()
        calls = []
        original_proposal = {"schema_version": 1, "slicing": ["api"], "slicing_required": ["api"]}
        class Runner:
            @staticmethod
            def main(argv, *, prepared_callback=None):
                revision = int(argv[argv.index("--proposal-revision") + 1])
                calls.append(revision)
                if len(calls) == 1:
                    return {"status": "revise", "stage": "proposal", "reason": "invalid schedule",
                            "previous_proposal": original_proposal, "validation_path": "/validation",
                            "technical_retries_used": 0}
                if len(calls) == 2:
                    raise OSError("temporary IO failure")
                feedback = json.loads(argv[argv.index("--proposal-feedback") + 1])
                self.assertEqual(original_proposal, feedback["previous_proposal"])
                self.assertEqual("Run", argv[argv.index("--authorization") + 1])
                return {"status": "blocked", "stage": "proposal", "reason": "test stop"}
        original_load = bootstrap.load
        def load_module(name, path=None):
            return Runner if name == "runner" else original_load(name, path)
        with patch.object(bootstrap, "load", side_effect=load_module), patch.object(bootstrap.time, "sleep"):
            result = bootstrap.worker(config)
        self.assertEqual("blocked", result["status"])
        self.assertEqual([0, 1, 1], calls)
        self.assertEqual(1, len(list((directory / "recovery").glob("*/attempt-*.json"))))
        self.assertFalse(run.exists())

    def test_bootstrap_error_budget_survives_worker_restart(self):
        run, directory, config = self.bootstrap_recovery_fixture()
        calls = []
        class Runner:
            @staticmethod
            def main(_argv, *, prepared_callback=None):
                calls.append(None)
                raise OSError("persistent error")
        original_load = bootstrap.load
        def load_module(name, path=None):
            return Runner if name == "runner" else original_load(name, path)
        with patch.object(bootstrap, "load", side_effect=load_module), patch.object(bootstrap.time, "sleep"):
            first = bootstrap.worker(config)
            second = bootstrap.worker(config)
        self.assertEqual("blocked", first["status"])
        self.assertEqual("blocked", second["status"])
        self.assertEqual("persistent error", second["reason"])
        self.assertEqual(3, second["bootstrap_retries_used"])
        self.assertEqual(5, len(calls))
        self.assertEqual(5, len(list((directory / "recovery").glob("*/attempt-*.json"))))
        self.assertFalse(run.exists())

    def test_bootstrap_changing_exception_reason_does_not_reset_budget(self):
        run, directory, config = self.bootstrap_recovery_fixture()
        calls = []
        class Runner:
            @staticmethod
            def main(_argv, *, prepared_callback=None):
                calls.append(None)
                raise OSError("error " + str(len(calls)))
        original_load = bootstrap.load
        def load_module(name, path=None):
            return Runner if name == "runner" else original_load(name, path)
        with patch.object(bootstrap, "load", side_effect=load_module), patch.object(bootstrap.time, "sleep"):
            result = bootstrap.worker(config)
        self.assertEqual("blocked", result["status"])
        self.assertEqual("error 4", result["reason"])
        self.assertEqual(4, len(calls))
        self.assertEqual(4, len(list((directory / "recovery").glob("*/attempt-*.json"))))
        self.assertFalse(run.exists())

    def test_bootstrap_recovery_rejects_rewritten_attempt_history(self):
        run, directory, config = self.bootstrap_recovery_fixture()
        calls = []
        class Runner:
            @staticmethod
            def main(_argv, *, prepared_callback=None):
                calls.append(None)
                if len(calls) <= 2:
                    raise OSError("temporary IO failure")
                return {"status": "blocked", "stage": "proposal", "reason": "test stop"}
        original_load = bootstrap.load
        def load_module(name, path=None):
            return Runner if name == "runner" else original_load(name, path)
        with patch.object(bootstrap, "load", side_effect=load_module), patch.object(bootstrap.time, "sleep"):
            first = bootstrap.worker(config)
        self.assertEqual("blocked", first["status"])
        attempts = sorted((directory / "recovery").glob("*/attempt-*.json"))
        self.assertEqual(2, len(attempts))
        changed = json.loads(attempts[0].read_text())
        changed["message"] = "rewritten"
        attempts[0].write_text(json.dumps(changed))
        calls.clear()
        with patch.object(bootstrap, "load", side_effect=load_module), patch.object(bootstrap.time, "sleep"):
            result = bootstrap.worker(config)
        self.assertEqual("blocked", result["status"])
        self.assertIn("history changed", result["recovery_error"])
        self.assertEqual(1, len(calls))
        self.assertFalse(run.exists())

    def test_bootstrap_recovery_never_rebases_a_changed_plan(self):
        run = self.project / "plans/.ship-runs/bootstrap-recovery"
        plan = self.project / "approved-plan.md"
        plan.write_text("original plan\n")
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        repositories = [{"id": "api", "path": str(self.repo)}]
        context = bootstrap.planner.context_module.build(self.project, "ship", "Implement plan", repositories, policy,
                                                          plan_path=str(plan))
        config = {"schema_version": 1, "workflow": "ship", "run_dir": str(run), "request": "Implement plan",
                  "authorization": "Run", "approved_at": self.now.isoformat(), "repositories": repositories,
                  "read_policy": policy, "host": "codex", "executable": str(self.executable), "plan_path": str(plan),
                  "project": str(self.project), "context_sha256": bootstrap.state.digest(context)}
        directory = bootstrap.bootstrap_directory(self.project, context, ())
        with bootstrap.state.open_directory(directory, create=True):
            pass
        bootstrap.journal.publish(directory / "bootstrap-config.json", config)
        calls = []
        class Runner:
            @staticmethod
            def main(_argv, *, prepared_callback=None):
                calls.append(None)
                plan.write_text("changed plan\n")
                return {"status": "running", "stage": "proposal"}
        original_load = bootstrap.load
        def load_module(name, path=None):
            return Runner if name == "runner" else original_load(name, path)
        with patch.object(bootstrap, "load", side_effect=load_module), patch.object(bootstrap.time, "sleep"):
            result = bootstrap.worker(config)
        self.assertEqual("blocked", result["status"], result)
        self.assertIn("input changed", result["reason"])
        self.assertEqual(1, len(calls))
        self.assertEqual("changed plan\n", plan.read_text())
        self.assertFalse(run.exists())

    def test_bootstrap_recovery_does_not_follow_symlinked_history(self):
        run, directory, config = self.bootstrap_recovery_fixture()
        outside = self.root / "outside-bootstrap-recovery"
        outside.mkdir()
        (outside / "user-file").write_text("preserve")
        (directory / "recovery").symlink_to(outside, target_is_directory=True)
        class Runner:
            @staticmethod
            def main(_argv, *, prepared_callback=None):
                raise OSError("temporary IO failure")
        original_load = bootstrap.load
        def load_module(name, path=None):
            return Runner if name == "runner" else original_load(name, path)
        with patch.object(bootstrap, "load", side_effect=load_module):
            result = bootstrap.worker(config)
        self.assertEqual("blocked", result["status"])
        self.assertIn("recovery_error", result)
        self.assertEqual("preserve", (outside / "user-file").read_text())
        self.assertEqual(["user-file"], [item.name for item in outside.iterdir()])
        self.assertFalse(run.exists())

    def test_auto_rejects_plan_changed_during_background_preparation(self):
        run = self.project / "plans/.ship-runs/changed-plan"
        plan = self.project / "plan.md"
        plan.write_text("Original plan\n")
        config = {"workflow": "ship", "run_dir": str(run), "request": "Implement plan", "authorization": "Run",
                  "approved_at": self.now.isoformat(), "repositories": [{"id": "api", "path": str(self.repo)}],
                  "read_policy": {"read_excludes": {}, "inherited_read_policy": None}, "host": "codex",
                  "executable": str(self.executable), "plan_path": str(plan), "project": str(self.project)}
        context = bootstrap.planner.context_module.build(self.project, "ship", config["request"],
            config["repositories"], config["read_policy"], plan_path=str(plan))
        config["context_sha256"] = bootstrap.state.digest(context)
        calls = []

        class ChangingRunner:
            @staticmethod
            def main(argv, *, prepared_callback=None):
                calls.append(argv)
                plan.write_text("Changed plan\n")
                return {"status": "running", "stage": "proposal"}

        with patch.object(bootstrap, "load", return_value=ChangingRunner):
            result = bootstrap.worker(config)
        self.assertEqual("blocked", result["status"])
        self.assertIn("input changed", result["reason"])
        self.assertEqual(1, len(calls))
        self.assertFalse(run.exists())

    def test_worker_deadline_uses_original_sealed_scheduler_binding(self):
        (self.run / "operations").mkdir(exist_ok=True)
        (self.run / "operations/scheduler.lock").touch()
        with self.assertRaisesRegex(ValueError, "deadline binding is missing"):
            schedule.journal.autonomous_deadline(self.contract)
        expected = schedule.binding(Path(self.contract), self.c, self.now)
        self.assertEqual(expected, schedule.journal.autonomous_deadline(self.contract))
        self.meta["started_at"] = (self.now - timedelta(seconds=2)).isoformat()
        self.save("run.json", self.meta)
        with self.assertRaisesRegex(ValueError, "deadline binding changed"):
            schedule.journal.autonomous_deadline(self.contract)

    def test_stopped_status_uses_expired_original_deadline(self):
        self.meta["started_at"] = (self.now - timedelta(days=2)).isoformat()
        self.save("run.json", self.meta)
        (self.run / "operations").mkdir(exist_ok=True)
        bound = schedule.binding(Path(self.contract), self.c, self.now)
        result = {"status": "stopped", "contract_path": self.contract}
        diagnostic = supervisor.load("status_diagnosis").attach_budget(
            result, self.contract, workflow, schedule.journal, schedule.runtime)["diagnosis"]
        self.assertEqual(bound.isoformat(), diagnostic["deadline_at"])
        self.assertEqual("scheduler-binding", diagnostic["deadline_source"])
        self.assertTrue(diagnostic["deadline_expired"])
        self.assertEqual("inspect-evidence", diagnostic["next_action"])

    def test_scheduler_uses_earlier_bootstrap_deadline_without_resetting_it(self):
        absolute = (self.now + timedelta(hours=3)).isoformat()
        self.c["autonomy_deadline_at"] = absolute
        self.save("contract.json", self.c)
        (self.run / "operations").mkdir(exist_ok=True)
        bound = schedule.binding(Path(self.contract), self.c, self.now)
        self.assertEqual(datetime.fromisoformat(absolute), bound)
        self.assertEqual(bound, schedule.journal.autonomous_deadline(self.contract))
        result = self.step(now=self.now + timedelta(hours=4))
        self.assertEqual("Autonomous deadline reached", result["reason"])

    def test_deadline_is_bound_to_the_run_and_cannot_reset_on_resume(self):
        self.ready()
        self.implement()
        with patch.object(schedule.review, "advance", side_effect=AssertionError("must not dispatch")):
            result = self.step(now=self.now + timedelta(days=2))
        self.assertEqual("Autonomous deadline reached", result["reason"])
        self.assertFalse(list((self.run / "operations").glob("*-task.json")))
        self.meta["started_at"] = self.now.isoformat()
        self.save("run.json", self.meta)
        with self.assertRaisesRegex(ValueError, "Scheduler binding differs"):
            self.step(now=self.now + timedelta(seconds=1))

    def test_requires_user_authorization(self):
        self.c.pop("autonomy")
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "autonomy authorization"):
            self.step()
        self.assertFalse((self.run / "operations/scheduler-start.json").exists())

    def test_missing_model_configuration_never_dispatches_a_reviewer(self):
        self.ready()
        self.implement()
        (self.project / ".agents/agent-models.yaml").unlink()
        with self.assertRaisesRegex(ValueError, "Agent adapter check failed"):
            self.step()
        self.assertFalse(list((self.run / "operations").glob("*-dispatch.json")))
        self.assertEqual("pre-review-passed", workflow.history(self.run / "api")[-1][2]["status"])

    def test_adapter_sync_never_overwrites_a_symlink_target(self):
        self.ready()
        self.implement()
        role = self.project / ".codex/agents/reviewer.toml"
        external = self.root / "external-role.toml"
        external.write_text("untouched")
        role.unlink()
        role.symlink_to(external)
        with self.assertRaisesRegex(ValueError, "Agent adapter sync failed"):
            self.step()
        self.assertEqual("untouched", external.read_text())
        self.assertFalse(list((self.run / "operations").glob("*-dispatch.json")))

    def test_expired_run_does_not_start_a_controller(self):
        self.meta["started_at"] = (self.now - timedelta(days=2)).isoformat()
        self.save("run.json", self.meta)
        with self.assertRaisesRegex(ValueError, "deadline reached"):
            supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("not-started", supervisor.status(self.contract)["status"])

    def test_missing_host_executable_does_not_start_a_controller(self):
        missing = self.project / "missing-host"
        with self.assertRaisesRegex(ValueError, "missing or not executable"):
            supervisor.start(self.project, self.contract, "codex", str(missing))
        self.assertEqual("not-started", supervisor.status(self.contract)["status"])
        self.assertFalse((self.run / "operations/supervisor-config.json").exists())

    def test_run_cli_resume_before_start_reports_missing_configuration(self):
        result = subprocess.run([sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                                 "resume", "--contract", self.contract], cwd=self.project, capture_output=True, text=True)
        self.assertEqual(1, result.returncode)
        self.assertIn("start this run first", json.loads(result.stderr)["reason"])

    def test_missing_model_configuration_is_reported_before_controller_starts(self):
        (self.project / ".agents/agent-models.yaml").unlink()
        with self.assertRaisesRegex(ValueError, "Agent adapter check failed"):
            supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("not-started", supervisor.status(self.contract)["status"])
        self.assertFalse((self.run / "operations/supervisor-config.json").exists())

    def test_autonomous_scheduler_requires_independent_review_policy(self):
        self.c["telemetry_policy"] = {"repair_phase_required": True}
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "operation-bound independent review"):
            self.step()
        with self.assertRaisesRegex(ValueError, "operation-bound independent review"):
            supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertFalse((self.run / "operations/scheduler-start.json").exists())

    def test_ready_state_without_author_operation_policy_is_not_dispatched(self):
        self.ready()
        outcome = self.step()
        self.assertEqual("blocked", outcome["status"])
        self.assertIn("operation-bound implementation policy", outcome["reason"])
        self.assertFalse(list((self.run / "operations").glob("auto-implement-*-dispatch.json")))


if __name__ == "__main__":
    unittest.main()
