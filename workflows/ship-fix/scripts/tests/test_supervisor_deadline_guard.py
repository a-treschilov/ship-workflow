"""A stuck synchronous helper cannot outlive an autonomous deadline."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import json
import importlib.util
import fcntl
import signal
import shutil
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from autonomous_schedule_fixtures import AutonomousScheduleFixture, supervisor, workflow


class SupervisorDeadlineGuardTests(AutonomousScheduleFixture, unittest.TestCase):
    def test_controller_deadline_is_rechecked_before_process_creation(self):
        self.ready()
        operations = self.run / "operations"
        real_datetime = datetime
        class Clock(real_datetime):
            @classmethod
            def now(cls, tz=None):
                current = real_datetime.now(tz)
                return current + timedelta(days=2) if (operations / "supervisor-config.json").exists() else current
        popen = subprocess.Popen
        launched = []
        def prevent_controller(argv, *args, **kwargs):
            if "--worker" in argv and any(str(item).endswith("autonomous_supervisor.py") for item in argv):
                launched.append(argv)
                raise AssertionError("Controller was launched after its deadline")
            return popen(argv, *args, **kwargs)
        with patch.object(supervisor, "datetime", Clock), \
             patch.object(supervisor.subprocess, "Popen", side_effect=prevent_controller):
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("uncertain", result["status"], result)
        self.assertIn("deadline reached before controller launch", result["reason"])
        self.assertTrue(result["reconciliation_required"])
        self.assertEqual([], launched)
        self.assertFalse((operations / "supervisor-status.json").exists())

    def test_controller_deadline_is_rechecked_after_launch_reservation(self):
        self.ready()
        reserved = [False]
        real_datetime = datetime
        class Clock(real_datetime):
            @classmethod
            def now(cls, tz=None):
                current = real_datetime.now(tz)
                return current + timedelta(days=2) if reserved[0] else current
        real_load = supervisor.load
        def load_with_clock(name):
            module = real_load(name)
            if name == "controller_launch_fence":
                reserve = module.reserve
                def reserve_then_expire(*args, **kwargs):
                    result = reserve(*args, **kwargs)
                    reserved[0] = True
                    return result
                module.reserve = reserve_then_expire
            return module
        popen = subprocess.Popen
        launched = []
        def prevent_controller(argv, *args, **kwargs):
            if "--worker" in argv and any(str(item).endswith("autonomous_supervisor.py") for item in argv):
                launched.append(argv)
                raise AssertionError("Controller was launched after its deadline")
            return popen(argv, *args, **kwargs)
        with patch.object(supervisor, "datetime", Clock), patch.object(supervisor, "load", side_effect=load_with_clock), \
             patch.object(supervisor.subprocess, "Popen", side_effect=prevent_controller):
            with self.assertRaisesRegex(ValueError, "deadline reached before controller launch"):
                supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertTrue(reserved[0])
        self.assertEqual([], launched)

    def test_hash_is_sent_to_guards_without_inherited_exclusions(self):
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        expected = workflow.sha(self.contract)
        config = {"contract_path": self.contract, "contract_sha256": expected}
        payloads = []
        class Input:
            def write(self, data):
                payloads.append(json.loads(data))
            def close(self):
                pass
        def spawn(*args, **kwargs):
            return SimpleNamespace(stdin=Input())
        with patch.object(supervisor, "paths", return_value=operations), \
             patch.object(supervisor.runtime, "guard"), \
             patch.object(supervisor.journal, "autonomous_deadline", return_value=datetime.now(timezone.utc) + timedelta(minutes=5)), \
             patch.object(supervisor.os, "getpid", return_value=100), \
             patch.object(supervisor.os, "getpgrp", return_value=100), \
             patch.object(supervisor.os, "read", return_value=b"1"), \
             patch.object(supervisor.select, "select", side_effect=lambda ready, *_: (ready, [], [])), \
             patch.object(supervisor.subprocess, "Popen", side_effect=spawn):
            lifetime, _ = supervisor.start_deadline_guard(config, 7, 8, 9)
            os.close(lifetime)
            supervisor.start_emergency_guard(config, 7, datetime.now(timezone.utc).isoformat(), 8, 9)
        self.assertEqual(2, len(payloads))
        self.assertTrue(all(payload["contract_sha256"] == expected for payload in payloads))
        self.assertTrue(all("inherited_policy" not in payload for payload in payloads))

    def test_controller_start_rejects_changed_receipt_contract(self):
        self.ready()
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        stop = operations / "supervisor-stop.json"
        stop.write_text('{"requested_at":"earlier"}')
        with self.assertRaisesRegex(ValueError, "contract changed"):
            supervisor.start(self.project, self.contract, "codex", str(self.executable),
                             expected_contract_sha256="0" * 64)
        self.assertFalse((self.run / "operations/supervisor-config.json").exists())
        self.assertEqual('{"requested_at":"earlier"}', stop.read_text())

    def exercise_stuck_helper(self, action):
        seconds = 30 if action.startswith("deadline") or action in {"guard-crash", "guard-freeze-deadline"} else 120
        self.c["autonomy_deadline_at"] = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()
        if action in {"crash", "crash-kill"}:
            self.c["autonomy"]["technical_retries"] = 0
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        before = workflow.history(self.run / "api")
        installed = self.project / ".agents/workflows/ship-fix"
        source = installed.resolve()
        installed.unlink()
        shutil.copytree(source, installed, ignore=shutil.ignore_patterns("__pycache__"))
        helper = installed / "scripts/ship_state.py"
        original = helper.read_text()
        started = self.project / "helper-started"
        child_pid = self.project / "helper-child-pid"
        signaled = self.project / "helper-signaled"
        ignore = (' signal.signal(signal.SIGTERM,lambda *_: pathlib.Path(' + repr(str(signaled)) + ').touch())\n'
                  if action in {"deadline-kill", "crash-kill"} else "")
        child = ("import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(120)"
                 if action in {"deadline-kill", "crash-kill"} else "import time; time.sleep(120)")
        shim = ('import sys\n'
                'if len(sys.argv)>1 and sys.argv[1]=="phase" and "--event" in sys.argv and '
                'sys.argv[sys.argv.index("--event")+1]=="phase-start":\n'
                ' import pathlib,subprocess,time,signal\n' + ignore +
                ' child=subprocess.Popen([sys.executable,"-c",' + repr(child) + '])\n'
                ' pathlib.Path(' + repr(str(child_pid)) + ').write_text(str(child.pid))\n'
                ' pathlib.Path(' + repr(str(started)) + ').touch()\n'
                ' time.sleep(120)\n')
        helper.write_text(shim + original)
        controller = supervisor
        guard_path = None
        policy_observations = self.project / "controller-inherited-policies.jsonl"
        if action in {"guard-cap", "guard-cap-resume", "guard-cap-race"}:
            isolated = self.root / "isolated-pre-dispatch-workflow"
            shutil.copytree(source, isolated, ignore=shutil.ignore_patterns("__pycache__"))
            module_path = isolated / "lib/autonomous_supervisor.py"
            content = module_path.read_text()
            marker = '                        result = schedule.step(config["project_root"], str(contract), config["host"], config["executable"],'
            self.assertEqual(1, content.count(marker))
            hook = ('                        child = subprocess.Popen([sys.executable, "-c", ' + repr(child) + '])\n'
                    '                        Path(' + repr(str(child_pid)) + ').write_text(str(child.pid))\n'
                    '                        Path(' + repr(str(started)) + ').touch()\n'
                    '                        time.sleep(120)\n')
            module_path.write_text(content.replace(marker, hook + marker))
            spec = importlib.util.spec_from_file_location("ship_test_pre_dispatch_supervisor", module_path)
            controller = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(controller)
        if getattr(self, "inherited_guard_test", False):
            isolated = self.root / "isolated-policy-workflow"
            shutil.copytree(source, isolated, ignore=shutil.ignore_patterns("__pycache__"))
            module_path = isolated / "lib/autonomous_supervisor.py"
            content = module_path.read_text()
            marker = "    try:\n        monitor = GuardMonitor(config, lock, restart=restart, inherited_policy=inherited_policy)"
            self.assertEqual(1, content.count(marker))
            record = ("    with open(" + repr(str(policy_observations)) + ", 'a') as observed:\n"
                      "        observed.write(json.dumps(inherited_policy) + '\\n')\n")
            module_path.write_text(content.replace(marker, record + marker))
            spec = importlib.util.spec_from_file_location("ship_test_policy_supervisor", module_path)
            controller = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(controller)
        if action == "guard-rearm-fail":
            isolated = self.root / "isolated-workflow"
            shutil.copytree(source, isolated, ignore=shutil.ignore_patterns("__pycache__"))
            module_path = isolated / "lib/autonomous_supervisor.py"
            spec = importlib.util.spec_from_file_location("ship_test_isolated_supervisor", module_path)
            controller = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(controller)
            guard_path = isolated / "lib/supervisor_guard.py"
        unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
        def cleanup_unrelated():
            if unrelated.poll() is None:
                unrelated.terminate()
            unrelated.wait(timeout=10)
        self.addCleanup(cleanup_unrelated)
        binding = ({"inherited_policy": ((str(self.repo), ("private",)),),
                    "expected_contract_sha256": workflow.sha(self.contract)}
                   if getattr(self, "inherited_guard_test", False) else {})
        launched = controller.start(self.project, self.contract, "codex", str(self.executable), **binding)
        self.assertEqual("running", launched["status"])
        def cleanup_controller():
            try:
                if os.getpgid(launched["pid"]) == launched["pid"]:
                    os.killpg(launched["pid"], signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.addCleanup(cleanup_controller)
        deadline = time.monotonic() + (70 if action.startswith("deadline") or action in {"guard-crash", "guard-freeze-deadline"} else 120)
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        diagnostic = self.run / "operations/supervisor-stderr"
        self.assertTrue(started.exists(), diagnostic.read_text() if diagnostic.exists() else "no supervisor diagnostic")
        check_at = time.monotonic()
        with self.assertRaisesRegex(ValueError, "already running"):
            controller.start(self.project, self.contract, "codex", str(self.executable))
        self.assertLess(time.monotonic() - check_at, 5)
        if action == "stop":
            guard_lock = self.run / "operations/supervisor-guard.lock"
            original_lock = guard_lock.with_name("supervisor-guard-original.lock")
            guard_lock.rename(original_lock)
            guard_lock.touch(mode=0o600)
            try:
                observed = controller.status(self.contract)
                self.assertEqual("uncertain", observed["status"], observed)
                self.assertTrue(observed["reconciliation_required"], observed)
                self.assertIn("guard lock changed", observed["reason"])
            finally:
                guard_lock.unlink()
                original_lock.rename(guard_lock)
            start = time.monotonic()
            self.assertEqual("stopping", controller.stop(self.contract)["status"])
            self.assertLess(time.monotonic() - start, 5)
        elif action in {"crash", "crash-kill"}:
            os.kill(launched["pid"], signal.SIGKILL)
        elif action == "anchor-crash":
            output = subprocess.check_output(["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "command="], text=True)
            anchors = []
            for line in output.splitlines():
                fields = line.strip().split(None, 2)
                if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit() and int(fields[1]) == launched["pid"] \
                        and "supervisor_anchor.py" in fields[2]:
                    anchors.append(int(fields[0]))
            self.assertEqual(1, len(anchors), anchors)
            os.kill(anchors[0], signal.SIGKILL)
        elif action in {"guard-crash", "guard-cap", "guard-cap-resume", "guard-cap-race", "guard-rearm-fail",
                        "guard-freeze-stop", "guard-freeze-deadline"}:
            previous = set()
            for number in range(2 if action in {"guard-cap", "guard-cap-resume", "guard-cap-race"} else 1):
                if number:
                    recorded = self.run / "operations/supervisor-guard-recovery/attempt-1.json"
                    while not recorded.exists() and time.monotonic() < deadline:
                        time.sleep(.05)
                    self.assertTrue(recorded.exists())
                guards = []
                while time.monotonic() < deadline:
                    output = subprocess.check_output(["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "command="], text=True)
                    guards = []
                    for line in output.splitlines():
                        fields = line.strip().split(None, 2)
                        if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit() and int(fields[1]) == launched["pid"] \
                                and "supervisor_guard.py" in fields[2] and int(fields[0]) not in previous:
                            guards.append(int(fields[0]))
                    if guards:
                        break
                    time.sleep(.05)
                self.assertEqual(1, len(guards), guards)
                previous.add(guards[0])
                if guard_path is not None:
                    guard_path.rename(guard_path.with_suffix(".removed"))
                os.kill(guards[0], signal.SIGSTOP if action in {"guard-freeze-stop", "guard-freeze-deadline"} else signal.SIGKILL)
                if action == "guard-freeze-stop":
                    self.assertEqual("stopping", controller.stop(self.contract)["status"])
                if action in {"guard-cap-resume", "guard-cap-race"} and number == 0:
                    first_child_pid = int(child_pid.read_text())
                    original_config_sha = launched["controller_config_sha256"]
                    original_deadline = launched["deadline_at"]
                    recorded = self.run / "operations/supervisor-guard-recovery/attempt-1.json"
                    if action == "guard-cap-resume":
                        while not recorded.exists() and time.monotonic() < deadline:
                            time.sleep(.05)
                        self.assertTrue(recorded.exists())
                    self.assertEqual("stopping", controller.stop(self.contract)["status"])
                    while time.monotonic() < deadline and controller.status(self.contract)["status"] != "stopped":
                        time.sleep(.05)
                    self.assertEqual("stopped", controller.status(self.contract)["status"])
                    self.assertTrue(recorded.exists())
                    with self.assertRaises(ProcessLookupError):
                        os.kill(first_child_pid, 0)
                    started.unlink()
                    launched = controller.start(self.project, self.contract, "codex", str(self.executable),
                        expected_contract_sha256=workflow.sha(self.contract),
                        expected_config_sha256=original_config_sha)
                    self.assertEqual("running", launched["status"])
                    self.assertEqual(original_config_sha, launched["controller_config_sha256"])
                    self.assertEqual(original_deadline, launched["deadline_at"])
                    while not started.exists() and time.monotonic() < deadline:
                        time.sleep(.05)
                    self.assertTrue(started.exists())
        elif action == "guard-failure":
            target = self.project / "outside-stop-target"
            target.write_text("untouched")
            stop_path = self.run / "operations/supervisor-stop.json"
            stop_path.symlink_to(target)
            status_path = self.run / "operations/supervisor-status.json"
            while time.monotonic() < deadline:
                if status_path.exists():
                    saved = json.loads(status_path.read_text())
                    if saved.get("reason") == "Supervisor deadline guard failed":
                        break
                time.sleep(.05)
            else:
                self.fail("Guard did not report the invalid stop marker")
            self.assertEqual("untouched", target.read_text())
            stop_path.unlink()
        elif action == "deadline-kill":
            while not signaled.exists() and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertTrue(signaled.exists())
            with self.assertRaisesRegex(ValueError, "already running"):
                controller.start(self.project, self.contract, "codex", str(self.executable))
        status = {}
        while time.monotonic() < deadline:
            status = controller.status(self.contract)
            if (status.get("status") in {"blocked", "stopped", "interrupted"}
                    or (status.get("status") == "uncertain"
                        and status.get("recorded_status") in {"blocked", "stopped"})):
                break
            time.sleep(.05)
        else:
            # The terminal result can be published during the final sleep or
            # while this test process is descheduled after its last poll.
            status = controller.status(self.contract)
        expected = {"deadline": "blocked", "deadline-kill": "blocked", "stop": "stopped",
                    "crash": "blocked", "crash-kill": "blocked", "guard-failure": "blocked",
                    "guard-crash": "blocked", "guard-cap": "blocked", "guard-cap-resume": "blocked", "guard-cap-race": "blocked",
                    "guard-freeze-stop": "stopped", "guard-freeze-deadline": "blocked",
                    "anchor-crash": "blocked",
                    "guard-rearm-fail": "blocked"}[action]
        if status.get("status") == "uncertain":
            self.assertEqual(expected, status.get("recorded_status"), status)
            self.assertTrue(status.get("reconciliation_required"), status)
            self.assertEqual("observe", status.get("next_action"), status)
            status = status["last_result"]
        self.assertEqual(expected, status.get("status"), {"status": status, "diagnostic": diagnostic.read_text() if diagnostic.exists() else ""})
        if action.startswith("deadline") or action in {"guard-crash", "guard-freeze-deadline"}:
            self.assertEqual("Autonomous deadline reached", status.get("reason"))
        if action == "guard-crash":
            records = sorted((self.run / "operations/supervisor-guard-recovery").glob("attempt-*.json"))
            self.assertEqual(1, len(records))
            self.assertEqual(-signal.SIGKILL, json.loads(records[0].read_text())["exit_code"])
        if action in {"guard-cap", "guard-cap-resume", "guard-cap-race"}:
            self.assertEqual("Supervisor deadline guard retries exhausted", status.get("reason"))
            records = sorted((self.run / "operations/supervisor-guard-recovery").glob("attempt-*.json"))
            self.assertEqual(2, len(records))
            self.assertEqual([1, 2], [json.loads(path.read_text())["attempt"] for path in records])
            with self.assertRaisesRegex(ValueError, "guard retries exhausted"):
                controller.start(self.project, self.contract, "codex", str(self.executable))
        if action == "guard-rearm-fail":
            self.assertEqual("Supervisor deadline guard recovery failed", status.get("reason"))
        if action == "anchor-crash":
            self.assertEqual("Supervisor process-group anchor failed", status.get("reason"))
        if action in {"stop", "guard-freeze-stop"}:
            self.assertEqual("Stop requested", status.get("reason"))
        if action == "guard-failure":
            self.assertEqual("Supervisor deadline guard failed", status.get("reason"))
        if action in {"crash", "crash-kill"}:
            self.assertEqual("Detached controller exited unexpectedly", status.get("reason"))
        if getattr(self, "inherited_guard_test", False):
            observations = [json.loads(line) for line in policy_observations.read_text().splitlines()]
            self.assertGreaterEqual(len(observations), 2)
            self.assertTrue(all(item == [[str(self.repo), ["private"]]] for item in observations), observations)
        self.assertIsNone(unrelated.poll())
        self.assertEqual(before, workflow.history(self.run / "api"))
        self.assertFalse(any((self.run / "telemetry").glob("auto-review-*-start.json")))
        self.assertTrue(child_pid.exists())
        with self.assertRaises(ProcessLookupError):
            os.kill(int(child_pid.read_text()), 0)

    def test_deadline_terminates_stuck_controller_and_helper(self):
        self.exercise_stuck_helper("deadline")

    def test_stop_interrupts_stuck_helper_without_waiting(self):
        self.exercise_stuck_helper("stop")

    def test_controller_crash_cleans_up_its_stuck_helper(self):
        self.exercise_stuck_helper("crash")

    def test_controller_restart_keeps_inherited_policy(self):
        self.inherited_guard_test = True
        self.exercise_stuck_helper("crash")

    def test_deadline_kills_helper_that_ignores_termination(self):
        self.exercise_stuck_helper("deadline-kill")

    def test_controller_crash_kills_helper_that_ignores_termination(self):
        self.exercise_stuck_helper("crash-kill")

    def test_guard_failure_stops_controller_without_following_symlink(self):
        self.exercise_stuck_helper("guard-failure")

    def test_deadline_is_enforced_after_guard_process_is_killed(self):
        self.exercise_stuck_helper("guard-crash")

    def test_repeated_guard_failures_exhaust_a_bounded_budget(self):
        self.exercise_stuck_helper("guard-cap")

    def test_guard_recovery_budget_persists_across_supervisor_restart(self):
        self.exercise_stuck_helper("guard-cap-resume")

    def test_stop_during_guard_restart_preserves_recovery_budget(self):
        self.exercise_stuck_helper("guard-cap-race")

    def test_failed_guard_restart_stops_without_leaving_a_helper(self):
        self.exercise_stuck_helper("guard-rearm-fail")

    def test_anchor_failure_stops_without_leaving_a_helper(self):
        self.exercise_stuck_helper("anchor-crash")

    def test_stop_recovers_when_guard_is_unresponsive(self):
        self.exercise_stuck_helper("guard-freeze-stop")

    def test_deadline_recovers_when_guard_is_unresponsive(self):
        self.exercise_stuck_helper("guard-freeze-deadline")

    def test_stop_during_startup_is_not_lost(self):
        self.ready()
        self.implement()
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        results, errors = [], []
        def delayed_models(*args, **kwargs):
            entered.set()
            if not release.wait(30):
                raise TimeoutError("test setup was not released")
        def launch():
            try:
                results.append(supervisor.start(self.project, self.contract, "codex", str(self.executable)))
            except Exception as error:
                errors.append(error)
        with patch.object(supervisor.schedule.review, "ensure_models", side_effect=delayed_models), \
             patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller launch")) as popen:
            thread = threading.Thread(target=launch, daemon=True)
            thread.start()
            self.assertTrue(entered.wait(30))
            self.assertEqual("stopping", supervisor.stop(self.contract)["status"])
            release.set()
            thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertEqual([], errors)
        popen.assert_not_called()
        self.assertEqual("stopped", results[0]["status"], results[0])
        self.assertEqual("Stop requested before controller creation", results[0]["reason"])
        status = supervisor.status(self.contract)
        self.assertEqual(("stopped", "pre-start", "start"),
                         (status["status"], status["stage"], status["next_action"]))
        self.assertTrue((self.run / "operations/supervisor-stop.json").exists())
        self.assertFalse((self.run / "operations/supervisor-config.json").exists())
        self.assertEqual("pre-review-passed", workflow.history(self.run / "api")[-1][2]["status"])

    def test_existing_supervisor_configuration_is_not_rewritten(self):
        self.ready()
        self.implement()
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        lock_path, control_path = operations / "supervisor.lock", operations / "supervisor-control.lock"
        lock_path.touch(mode=0o600)
        control_path.touch(mode=0o600)
        supervisor.schedule.binding(Path(self.contract), self.c, datetime.now(timezone.utc))
        config = {"schema_version": 1, "project_root": str(self.project), "contract_path": self.contract,
                  "contract_sha256": workflow.sha(self.contract), "host": "codex", "executable": str(self.executable),
                  "lock_device": lock_path.stat().st_dev, "lock_inode": lock_path.stat().st_ino,
                  "control_device": control_path.stat().st_dev, "control_inode": control_path.stat().st_ino}
        config_path = operations / "supervisor-config.json"
        supervisor.journal.publish(config_path, config)
        # A legacy controller with a saved result and its existing guard can
        # be resumed without rewriting its pre-guard-identity configuration.
        (operations / "supervisor-guard.lock").touch(mode=0o600)
        supervisor.journal.publish(operations / "supervisor-status.json", {"status": "blocked", "reason": "legacy result"})
        original = config_path.read_bytes()
        launched = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", launched["status"])
        self.assertIn(supervisor.stop(self.contract)["status"], {"stopping", "not-running"})
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and supervisor.status(self.contract)["status"] in {"running", "stopping"}:
            time.sleep(.05)
        self.assertEqual(original, config_path.read_bytes())
        self.assertEqual({"schema_version": 1, "device": (operations / "supervisor-guard.lock").stat().st_dev,
                          "inode": (operations / "supervisor-guard.lock").stat().st_ino},
                         json.loads((operations / "supervisor-guard-binding.json").read_text()))

    def test_missing_guard_component_is_reported_before_start(self):
        source = Path(supervisor.__file__).resolve().parent.parent
        isolated = self.root / "isolated-incomplete-workflow"
        shutil.copytree(source, isolated, ignore=shutil.ignore_patterns("__pycache__"))
        (isolated / "lib/supervisor_guard_recovery.py").unlink()
        spec = importlib.util.spec_from_file_location("ship_test_incomplete_supervisor", isolated / "lib/autonomous_supervisor.py")
        controller = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(controller)
        with self.assertRaisesRegex(ValueError, "guard is missing"):
            controller.start(self.project, self.contract, "codex", str(self.executable))
        self.assertFalse((self.run / "operations/supervisor-config.json").exists())

    def test_completed_controller_does_not_wait_forever_for_unresponsive_guard(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        started, release = self.project / "review-started", self.project / "release-review"
        self.addCleanup(release.touch)
        code = self.executable.read_text().replace("sys.stdin.read()", "sys.stdin.read()\n"
            "import time\nmarker=pathlib.Path(" + repr(str(started)) + ")\n"
            "release=pathlib.Path(" + repr(str(release)) + ")\nmarker.touch()\n"
            "while not release.exists(): time.sleep(.02)")
        self.executable.write_text(code)
        launched = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 180
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertTrue(started.exists())
        output = subprocess.check_output(["ps", "-A", "-o", "pid=", "-o", "ppid=", "-o", "command="], text=True)
        guards = [int(parts[0]) for parts in (line.strip().split(None, 2) for line in output.splitlines())
                  if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit()
                  and int(parts[1]) == launched["pid"] and "supervisor_guard.py" in parts[2]]
        self.assertEqual(1, len(guards))
        os.kill(guards[0], signal.SIGSTOP)
        release.touch()
        status = {}
        while time.monotonic() < deadline:
            status = supervisor.status(self.contract)
            if status.get("status") == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("blocked", status.get("status"), status)
        self.assertEqual("gates-passed", status.get("stage"))
        with self.assertRaises(ProcessLookupError):
            os.kill(guards[0], 0)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_stop_is_recorded_while_only_guard_lock_is_held(self):
        directory = self.run / "operations"
        directory.mkdir(exist_ok=True)
        with supervisor.workflow.state.open_directory(directory) as parent:
            guard = supervisor.lock_file(parent, "supervisor-guard.lock")
            try:
                fcntl.flock(guard, fcntl.LOCK_EX)
                self.assertEqual("stopping", supervisor.stop(self.contract)["status"])
                self.assertTrue((directory / "supervisor-stop.json").is_file())
            finally:
                os.close(guard)

    def test_controller_crash_retries_are_bounded_without_state_progress(self, corrupt_recovery=False):
        self.ready()
        self.implement()
        before = workflow.history(self.run / "api")
        if corrupt_recovery:
            recovery = supervisor.load("controller_recovery")
            seeded = recovery.record(self.contract, workflow.sha(self.contract), RuntimeError("earlier"),
                                     workflow=workflow, journal=supervisor.journal, runtime=supervisor.runtime)
            Path(seeded["controller_recovery_path"]).write_text("{}")
        installed = self.project / ".agents/workflows/ship-fix"
        source = installed.resolve()
        installed.unlink()
        shutil.copytree(source, installed, ignore=shutil.ignore_patterns("__pycache__"))
        helper = installed / "scripts/ship_state.py"
        original = helper.read_text()
        shim = ('import os,signal,sys,time\n'
                'if len(sys.argv)>1 and sys.argv[1]=="phase" and "--event" in sys.argv and '
                'sys.argv[sys.argv.index("--event")+1]=="phase-start":\n'
                ' if os.getppid()!=os.getpgrp(): sys.exit(7)\n'
                ' os.kill(os.getppid(),signal.SIGKILL)\n'
                ' time.sleep(120)\n')
        helper.write_text(shim + original)
        self.assertEqual("running", supervisor.start(self.project, self.contract, "codex", str(self.executable))["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 180
        status = {}
        while time.monotonic() < deadline:
            status = supervisor.status(self.contract)
            if status.get("status") == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("blocked", status.get("status"), status)
        self.assertEqual("Controller restart recovery failed" if corrupt_recovery else "Detached controller exited unexpectedly",
                         status.get("reason"))
        records = list((self.run / "operations/controller-recovery").glob("*/attempt-*.json"))
        self.assertEqual(1 if corrupt_recovery else 2, len(records))
        self.assertEqual(before, workflow.history(self.run / "api"))

    def test_corrupt_controller_recovery_stops_without_a_restart_loop(self):
        self.test_controller_crash_retries_are_bounded_without_state_progress(corrupt_recovery=True)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(loader.loadTestsFromName(name, SupervisorDeadlineGuardTests) for name in (
        "test_controller_deadline_is_rechecked_before_process_creation",
        "test_hash_is_sent_to_guards_without_inherited_exclusions",
        "test_controller_restart_keeps_inherited_policy",
        "test_controller_start_rejects_changed_receipt_contract",
        "test_deadline_terminates_stuck_controller_and_helper", "test_stop_interrupts_stuck_helper_without_waiting",
        "test_controller_crash_cleans_up_its_stuck_helper", "test_deadline_kills_helper_that_ignores_termination",
        "test_controller_crash_kills_helper_that_ignores_termination", "test_stop_during_startup_is_not_lost",
        "test_guard_failure_stops_controller_without_following_symlink", "test_existing_supervisor_configuration_is_not_rewritten",
        "test_deadline_is_enforced_after_guard_process_is_killed", "test_repeated_guard_failures_exhaust_a_bounded_budget",
        "test_guard_recovery_budget_persists_across_supervisor_restart", "test_stop_during_guard_restart_preserves_recovery_budget",
        "test_failed_guard_restart_stops_without_leaving_a_helper",
        "test_anchor_failure_stops_without_leaving_a_helper", "test_missing_guard_component_is_reported_before_start",
        "test_stop_recovers_when_guard_is_unresponsive", "test_deadline_recovers_when_guard_is_unresponsive",
        "test_completed_controller_does_not_wait_forever_for_unresponsive_guard",
        "test_stop_is_recorded_while_only_guard_lock_is_held",
        "test_controller_crash_retries_are_bounded_without_state_progress",
        "test_corrupt_controller_recovery_stops_without_a_restart_loop"))
