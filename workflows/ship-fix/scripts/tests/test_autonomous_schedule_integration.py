"""Exercise scheduler integration with real state, filesystem and process boundaries."""

from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
import fcntl
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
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
    def test_bound_dependency_recovery_cli_observes_changed_service_once(self):
        ready = self.project / "service-ready"
        probe_started = self.project / "service-probe-started"
        probe_release = self.project / "service-probe-release"
        self.c["autonomy"]["technical_retries"] = 0
        self.c["autonomy"]["recovery_retries"] = 1
        self.c["pre_review_checks"]["api"][0].pop("command", None)
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c",
            "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(ready)) + ").exists() else 1)"]
        probe_code = ("import pathlib,sys,time\n"
                      "if not pathlib.Path(" + repr(str(ready)) + ").exists(): sys.exit(7)\n"
                      "pathlib.Path(" + repr(str(probe_started)) + ").write_text('started')\n"
                      "while not pathlib.Path(" + repr(str(probe_release)) + ").exists(): time.sleep(.02)\n")
        self.c["pre_review_checks"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", probe_code], "unavailable_exit_code": 7}
        self.save("contract.json", self.c)
        self.ready()
        self.source.write_text("after\n")
        matrix = self.save("matrix.json", self.artifact(criteria=[{"criterion_id": "fix.ac-1",
            "implementation": "source.txt", "assertion": "null returns expected value", "status": "unverified",
            "reason": "independent acceptance pending", "evidence_paths": []}]))
        self.move("implemented", matrix_path=matrix, original_agent_id="original-1")
        for index, (cleanup, _, _) in enumerate(self._cleanups):
            if cleanup == self.temp.cleanup:
                del self._cleanups[index]
                break
        else:
            self.fail("Temporary fixture cleanup is missing")
        self.addCleanup(self.cleanup_controller_fixture)
        self.addCleanup(probe_release.touch)
        started = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", started["status"], started)
        operations = self.run / "operations"
        deadline = time.monotonic() + 180
        saved = None
        while time.monotonic() < deadline:
            path = operations / "supervisor-status.json"
            if path.exists():
                candidate = json.loads(path.read_text())
                if (candidate.get("status") == "blocked" and candidate.get("blocker")
                        and self.controller_locks_free()):
                    saved = candidate
                    break
            time.sleep(.1)
        self.assertIsNotNone(saved, "Controller did not record the unavailable dependency")
        self.assertEqual("Declared check dependency is unavailable", saved["reason"])
        selected = workflow.sha(self.contract)
        config_sha = started["controller_config_sha256"]
        runner = self.project / ".agents/workflows/ship-fix/scripts/ship_run.py"
        repositories = [{"id": name, "path": path} for name, path in self.c["repo_paths"].items()]
        policy = {"read_excludes": self.c.get("read_excludes", {}),
                  "inherited_read_policy": self.c.get("inherited_read_policy")}
        command = [sys.executable, "-I", "-B", str(runner), "recover", "--contract", self.contract,
                   "--blocker", saved["blocker"], "--reason", "Service restored",
                   "--contract-sha256", selected, "--controller-config-sha256", config_sha,
                   "--repositories", json.dumps(repositories), "--read-policy", json.dumps(policy)]
        before = (operations / "supervisor-config.json").read_bytes()
        original_deadline = (operations / "scheduler-start.json").read_bytes()
        original_history = workflow.history(self.run / "api")
        original_states = {str(path): path.read_bytes() for _, path, _ in original_history}
        baseline = Path(original_history[-1][2]["baseline_dir"])
        original_baselines = {str(path): path.read_bytes() for path in baseline.rglob("*") if path.is_file()}
        self.assertTrue(original_baselines)
        def request(argv=command):
            completed = subprocess.run(argv, cwd=self.project, capture_output=True, text=True, timeout=90)
            self.assertEqual(0, completed.returncode, completed.stderr)
            return json.loads(completed.stdout)
        status_command = [sys.executable, "-I", "-B", str(runner), "status", "--contract", self.contract,
                          "--contract-sha256", selected, "--controller-config-sha256", config_sha,
                          "--repositories", json.dumps(repositories), "--read-policy", json.dumps(policy)]
        status = request(status_command)
        self.assertEqual("blocked", status["status"], status)
        self.assertEqual(("pre-review", "api", saved["blocker"], "recover"),
                         (status["diagnosis"]["stage"], status["diagnosis"]["repo"],
                          status["diagnosis"]["evidence"]["blocker"], status["diagnosis"]["next_action"]))
        probe_stdout = operations / (saved["blocker"] + "-stdout")
        original_stdout = probe_stdout.read_bytes()
        try:
            probe_stdout.write_bytes(original_stdout + b"changed")
            self.assertEqual("uncertain", request(status_command)["status"])
        finally:
            probe_stdout.write_bytes(original_stdout)
        with (operations / (saved["phase_id"] + ".lock")).open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual("uncertain", request(status_command)["status"])
        legacy = request(command[:command.index("--contract-sha256")])
        self.assertEqual("uncertain", legacy["status"], legacy)
        self.assertFalse(list(operations.glob("same-run-recovery-*-request.json")))
        for flag, replacement in (("--blocker", "recovery-probe-" + "0" * 64),
                                  ("--controller-config-sha256", "0" * 64)):
            altered = list(command)
            altered[altered.index(flag) + 1] = replacement
            refused = subprocess.run(altered, cwd=self.project, capture_output=True, text=True, timeout=90)
            self.assertNotEqual(0, refused.returncode)
            self.assertFalse(list(operations.glob("same-run-recovery-*-request.json")))
        stop = operations / "supervisor-stop.json"
        supervisor.journal.publish(stop, {"reason": "Stop requested"})
        try:
            self.assertEqual("blocked", request()["status"])
            self.assertFalse(list(operations.glob("same-run-recovery-*-request.json")))
        finally:
            stop.unlink()
        for name in ("supervisor-request.lock", "same-run-recovery.lock"):
            with (operations / name).open("rb") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                busy = request()
            self.assertEqual("uncertain", busy["status"], busy)
            self.assertFalse(list(operations.glob("same-run-recovery-*-request.json")))
        control_path = operations / "supervisor-control.lock"
        contended = threading.Event()
        original_flock = fcntl.flock
        def watch_control(fd, flags):
            try:
                return original_flock(fd, flags)
            except BlockingIOError:
                if flags == fcntl.LOCK_EX | fcntl.LOCK_NB and os.path.samestat(os.fstat(fd), os.stat(control_path)):
                    contended.set()
                raise
        fake_ledger = Mock()
        fake_ledger.recover.return_value = {"status": "blocked", "reason": "Existing correction"}
        original_load = supervisor.load
        def choose_fake_ledger(name):
            return fake_ledger if name == "recovery_ledger" else original_load(name)
        with control_path.open("rb") as handle:
            original_flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(supervisor.fcntl, "flock", side_effect=watch_control), \
                 patch.object(supervisor, "load", side_effect=choose_fake_ledger), ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(supervisor.bound_dependency_recovery, self.project, self.contract, saved["blocker"],
                    "Concurrent correction", inherited_policy=(), expected_contract_sha256=selected,
                    expected_config_sha256=config_sha)
                try:
                    self.assertTrue(contended.wait(30), "Recovery did not observe the held control lock")
                finally:
                    original_flock(handle, fcntl.LOCK_UN)
                self.assertEqual("blocked", future.result(timeout=30)["status"])
        self.assertTrue(fake_ledger.recover.call_args.kwargs["controller_contended"])
        ledger = supervisor.load("recovery_ledger")
        original_load, original_observe = supervisor.load, ledger.probe.observe
        entered, release = threading.Event(), threading.Event()
        def delayed_probe(*args, **kwargs):
            entered.set()
            if not release.wait(30):
                raise TimeoutError("Test did not release recovery observation")
            return original_observe(*args, **kwargs)
        def select_ledger(name):
            return ledger if name == "recovery_ledger" else original_load(name)
        with patch.object(supervisor, "load", side_effect=select_ledger), \
             patch.object(ledger.probe, "observe", side_effect=delayed_probe), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(supervisor.bound_dependency_recovery, self.project, self.contract, saved["blocker"],
                "Service restored", inherited_policy=(), expected_contract_sha256=selected,
                expected_config_sha256=config_sha)
            try:
                self.assertTrue(entered.wait(30), "Recovery did not reach its observation")
                stopped = supervisor.stop(self.contract)
                self.assertEqual("stopping", stopped["status"], stopped)
                self.assertTrue(stop.exists())
            finally:
                release.set()
            interrupted = future.result(timeout=30)
        self.assertEqual("uncertain", interrupted["status"], interrupted)
        self.assertFalse(list(operations.glob("same-run-recovery-*-request.json")))
        stop.unlink()
        ready.touch()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = list(pool.map(lambda _: request(), range(2)))
        self.assertTrue(all(result["status"] in {"running", "uncertain", "recorded"} for result in first), first)
        until_probe = time.monotonic() + 10
        while not probe_started.exists() and time.monotonic() < until_probe:
            time.sleep(.02)
        self.assertTrue(probe_started.exists(), "Recovery probe did not start")
        live_status = request(status_command)
        self.assertEqual("observe", live_status["diagnosis"]["next_action"], live_status)
        probe_release.touch()
        while time.monotonic() < deadline:
            result = request()
            if result["status"] == "recorded":
                break
            self.assertIn(result["status"], {"running", "uncertain"}, result)
            time.sleep(.1)
        else:
            self.fail("Recovery observation did not finish")
        self.assertEqual("available", result["observation"]["status"])
        self.assertEqual((1, 1), (result["recovery_retries_used"], result["recovery_retries_limit"]))
        after_status = request(status_command)
        self.assertEqual("resume", after_status["diagnosis"]["next_action"], after_status)
        recovered_evidence = after_status["diagnosis"]["evidence"]["recovery_result"]
        self.assertEqual(("available", result["result_path"]),
                         (recovered_evidence["status"], recovered_evidence["result_path"]))
        requests = list(operations.glob("same-run-recovery-*-request.json"))
        self.assertEqual(1, len(requests))
        reservation = json.loads(requests[0].read_text())
        self.assertEqual(saved["blocker"], reservation["blocker"])
        self.assertEqual(reservation["before_sha256"], hashlib.sha256(Path(reservation["before_path"]).read_bytes()).hexdigest())
        outcome = json.loads(Path(result["result_path"]).read_text())
        self.assertEqual(outcome["after_sha256"], hashlib.sha256(Path(outcome["after_path"]).read_bytes()).hexdigest())
        repeated = list(command)
        repeated[repeated.index("--reason") + 1] = "Same correction requested again"
        joined = request(repeated)
        self.assertEqual("recorded", joined["status"], joined)
        self.assertEqual(str(requests[0]), joined["recovery_path"])
        self.assertEqual("Service restored", joined["reason"])
        self.assertEqual(before, (operations / "supervisor-config.json").read_bytes())
        self.assertEqual(original_deadline, (operations / "scheduler-start.json").read_bytes())
        self.assertEqual(original_history, workflow.history(self.run / "api"))
        self.assertEqual(original_states, {path: Path(path).read_bytes() for path in original_states})
        self.assertEqual(original_baselines, {path: Path(path).read_bytes() for path in original_baselines})
        resume_command = list(status_command)
        resume_command[4] = "resume"
        resumed = request(resume_command)
        self.assertEqual("running", resumed["status"], resumed)
        until = time.monotonic() + 120
        while time.monotonic() < until:
            events = workflow.history(self.run / "api")
            if any(event.get("status") == "pre-review-passed" for _, _, event in events):
                break
            time.sleep(.1)
        else:
            self.fail("The corrected pre-review check did not pass in the original run")
        self.assertEqual(original_deadline, (operations / "scheduler-start.json").read_bytes())
        self.assertEqual(original_states, {path: Path(path).read_bytes() for path in original_states})

    def assert_controller_lock_available(self, directory):
        descriptor = os.open(directory / "supervisor.lock", os.O_RDWR | os.O_NOFOLLOW)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(descriptor)

    def bind_fixture_guard(self, directory, config):
        guard = directory / "supervisor-guard.lock"
        guard.touch(mode=0o600)
        info = guard.stat()
        supervisor.journal.publish(directory / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": info.st_dev, "inode": info.st_ino})
        config.update(guard_device=info.st_dev, guard_inode=info.st_ino)
        (directory / "supervisor-config.json").write_text(json.dumps(config))

    def controller_locks_free(self):
        directory = Path(self.contract).parent / "operations"
        descriptors = []
        try:
            for name in ("supervisor.lock", "supervisor-guard.lock"):
                path = directory / name
                descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
                descriptors.append(descriptor)
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return False
                opened, named = os.fstat(descriptor), os.stat(path, follow_symlinks=False)
                if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
                    return False
            return True
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)

    def stop_controller_and_wait(self):
        until = time.monotonic() + 180
        while time.monotonic() < until:
            if supervisor.stop(self.contract)["status"] == "not-running":
                return
            time.sleep(.1)
        self.fail("Controller or guard did not release its lock after stop; fixture retained at " + str(self.root))

    def cleanup_controller_fixture(self):
        try:
            self.stop_controller_and_wait()
        except BaseException:
            # unittest continues running cleanups after an error. Retain the
            # fixture if a controller or its guard may still be using it.
            self.temp._finalizer.detach()
            raise
        self.temp.cleanup()

    def test_bound_preflight_recovery_cli_joins_concurrent_requests(self):
        ready = self.project / "environment-ready"
        self.c["autonomy"]["technical_retries"] = 0
        self.c["autonomy"]["preflight_recovery_retries"] = 1
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "environment is ready", "argv": [sys.executable, "-I", "-B", "-c",
            "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(ready)) + ").exists() else 1)"]}
        self.save("contract.json", self.c)
        self.move("initialized")
        for index, (cleanup, _, _) in enumerate(self._cleanups):
            if cleanup == self.temp.cleanup:
                del self._cleanups[index]
                break
        else:
            self.fail("Temporary fixture cleanup is missing")
        self.addCleanup(self.cleanup_controller_fixture)
        started = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", started["status"])
        operations = self.run / "operations"
        deadline = time.monotonic() + 180
        saved = None
        while time.monotonic() < deadline:
            path = operations / "supervisor-status.json"
            if path.exists():
                candidate = json.loads(path.read_text())
                if candidate.get("status") == "blocked" and candidate.get("stage") == "preflight" and self.controller_locks_free():
                    saved = candidate
                    break
            time.sleep(.1)
        self.assertIsNotNone(saved, "Failed preflight did not settle")
        original_config = (operations / "supervisor-config.json").read_bytes()
        original_deadline = (operations / "scheduler-start.json").read_bytes()
        original_end = (self.run / "telemetry" / (saved["phase_id"] + "-end.json")).read_bytes()
        ready.touch()
        runner = self.project / ".agents/workflows/ship-fix/scripts/ship_run.py"
        repositories = [{"id": name, "path": path} for name, path in self.c["repo_paths"].items()]
        read_policy = {"read_excludes": self.c.get("read_excludes", {}),
                       "inherited_read_policy": self.c.get("inherited_read_policy")}
        command = [sys.executable, "-I", "-B", str(runner), "recover-preflight", "--contract", self.contract,
                   "--repo", "api", "--reason", "Corrected the environment", "--contract-sha256", workflow.sha(self.contract),
                   "--controller-config-sha256", started["controller_config_sha256"],
                   "--repositories", json.dumps(repositories), "--read-policy", json.dumps(read_policy)]
        def invoke():
            return subprocess.run(command, cwd=self.project, capture_output=True, text=True, timeout=120)
        invalid_command = list(command)
        invalid_command[invalid_command.index("--controller-config-sha256") + 1] = "0" * 64
        invalid = subprocess.run(invalid_command, cwd=self.project, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(0, invalid.returncode)
        self.assertEqual([], list(operations.glob(saved["phase_id"] + "-recovery-*.json")))
        status_path = operations / "supervisor-status.json"
        original_status = status_path.read_bytes()
        try:
            status_path.write_text(json.dumps({**saved, "stage": "gates"}))
            wrong_stage = invoke()
            self.assertNotEqual(0, wrong_stage.returncode)
            status_path.write_text(json.dumps({**saved, "phase_id": "auto-preflight-" + "0" * 64}))
            wrong_phase = invoke()
            self.assertEqual(0, wrong_phase.returncode, wrong_phase.stderr)
            self.assertEqual("uncertain", json.loads(wrong_phase.stdout)["status"])
            self.assertEqual([], list(operations.glob(saved["phase_id"] + "-recovery-*.json")))
        finally:
            status_path.write_bytes(original_status)
        legacy_command = command[:command.index("--contract-sha256")]
        legacy = subprocess.run(legacy_command, cwd=self.project, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, legacy.returncode, legacy.stderr)
        self.assertEqual("uncertain", json.loads(legacy.stdout)["status"])
        self.assertEqual([], list(operations.glob(saved["phase_id"] + "-recovery-*.json")))
        stop = operations / "supervisor-stop.json"
        stop.write_text('{"requested": true}')
        try:
            stopped = invoke()
            self.assertEqual(0, stopped.returncode, stopped.stderr)
            self.assertEqual("blocked", json.loads(stopped.stdout)["status"])
            self.assertEqual([], list(operations.glob(saved["phase_id"] + "-recovery-*.json")))
        finally:
            stop.unlink()
        for name in ("gates-step.lock", "supervisor-request.lock"):
            with self.subTest(busy_lock=name), (operations / name).open("rb") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                busy_request = invoke()
            self.assertEqual(0, busy_request.returncode, busy_request.stderr)
            self.assertEqual("uncertain", json.loads(busy_request.stdout)["status"])
            self.assertEqual([], list(operations.glob(saved["phase_id"] + "-recovery-*.json")))
        with (operations / "supervisor.lock").open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            busy = invoke()
        self.assertEqual(0, busy.returncode, busy.stderr)
        self.assertEqual("uncertain", json.loads(busy.stdout)["status"])
        self.assertEqual([], list(operations.glob(saved["phase_id"] + "-recovery-*.json")))
        entered, release = threading.Event(), threading.Event()
        decision = supervisor.schedule.gates.preflight_recovery.decision
        def delayed_decision(*args, **kwargs):
            entered.set()
            if not release.wait(30):
                raise TimeoutError("Test did not release preflight recovery")
            return decision(*args, **kwargs)
        with patch.object(supervisor.schedule.gates.preflight_recovery, "decision", side_effect=delayed_decision), \
             ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(supervisor.bound_preflight_recovery, self.project, self.contract, "api",
                "Corrected the environment", inherited_policy=(), expected_contract_sha256=workflow.sha(self.contract),
                expected_config_sha256=started["controller_config_sha256"])
            try:
                self.assertTrue(entered.wait(30), "Recovery did not reach preflight verification")
                stopping = supervisor.stop(self.contract)
                self.assertEqual("stopping", stopping["status"], stopping)
                self.assertTrue(stop.exists())
            finally:
                release.set()
            interrupted = pending.result(timeout=30)
        self.assertEqual("uncertain", interrupted["status"], interrupted)
        self.assertEqual([], list(operations.glob(saved["phase_id"] + "-recovery-*.json")))
        stop.unlink()
        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(invoke) for _ in range(2)]
            results = [call.result(timeout=130) for call in calls]
        for result in results:
            self.assertEqual(0, result.returncode, result.stderr)
        records = [json.loads(result.stdout) for result in results]
        self.assertEqual(["recorded", "recorded"], sorted(item["status"] for item in records))
        self.assertEqual(1, sum(bool(item.get("rejoined")) for item in records))
        self.assertEqual(records[0]["recovery_path"], records[1]["recovery_path"])
        marker = Path(records[0]["recovery_path"])
        self.assertTrue(marker.is_file())
        self.assertEqual(original_config, (operations / "supervisor-config.json").read_bytes())
        self.assertEqual(original_deadline, (operations / "scheduler-start.json").read_bytes())
        self.assertEqual(original_end, (self.run / "telemetry" / (saved["phase_id"] + "-end.json")).read_bytes())
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])

    def test_unbound_preflight_recovery_requires_original_controller_selection(self):
        self.exercise_recover_preflight_resumes_same_controller(bound=False)

    def test_bound_preflight_recovery_resumes_same_controller_and_rechecks(self):
        self.exercise_recover_preflight_resumes_same_controller(bound=True)

    def exercise_recover_preflight_resumes_same_controller(self, *, bound):
        ready = self.project / "environment-ready"
        self.c["autonomy"]["technical_retries"] = 0
        self.c["autonomy"]["preflight_recovery_retries"] = 1
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "environment is ready", "argv": [sys.executable, "-I", "-B", "-c",
            "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(ready)) + ").exists() else 1)"]}
        self.save("contract.json", self.c)
        self.move("initialized")
        for index, (cleanup, _, _) in enumerate(self._cleanups):
            if cleanup == self.temp.cleanup:
                del self._cleanups[index]
                break
        else:
            self.fail("Temporary fixture cleanup is missing")
        self.addCleanup(self.cleanup_controller_fixture)
        started = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", started["status"])
        directory = Path(self.contract).parent / "operations"
        until = time.monotonic() + 180
        while time.monotonic() < until:
            status_path = directory / "supervisor-status.json"
            if status_path.exists():
                saved = json.loads(status_path.read_text())
                if saved.get("status") == "blocked" and saved.get("stage") == "preflight":
                    break
            time.sleep(.1)
        else:
            self.fail("Controller did not record the failed preflight")
        until = time.monotonic() + 120
        while time.monotonic() < until:
            observed = supervisor.status(self.contract)
            if observed.get("status") == "blocked" and observed.get("phase_id") == saved["phase_id"]:
                break
            if (observed.get("status") == "uncertain" and observed.get("last_result") == saved
                    and self.controller_locks_free()):
                break
            time.sleep(.1)
        else:
            self.fail("Controller did not stop after the failed preflight")
        original_phase = saved["phase_id"]
        original_end = (self.run / "telemetry" / (original_phase + "-end.json")).read_bytes()
        original_deadline = (directory / "scheduler-start.json").read_bytes()
        original_config = (directory / "supervisor-config.json").read_bytes()
        ready.touch()
        command = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py"]
        repositories = [{"id": name, "path": path} for name, path in self.c["repo_paths"].items()]
        read_policy = {"read_excludes": self.c.get("read_excludes", {}),
                       "inherited_read_policy": self.c.get("inherited_read_policy")}
        selection = (["--contract-sha256", workflow.sha(self.contract),
                      "--controller-config-sha256", started["controller_config_sha256"],
                      "--repositories", json.dumps(repositories), "--read-policy", json.dumps(read_policy)] if bound else [])
        if bound:
            status = subprocess.run([*command, "status", "--contract", self.contract, *selection],
                                    cwd=self.project, capture_output=True, text=True, timeout=120)
            self.assertEqual(0, status.returncode, status.stderr)
            diagnosed = json.loads(status.stdout)
            self.assertEqual("recover-preflight", diagnosed["diagnosis"]["next_action"], diagnosed)
        recovery = subprocess.run([*command, "recover-preflight", "--contract", self.contract,
                                   "--repo", "api", "--reason", "Created environment-ready marker", *selection],
                                  cwd=self.project, capture_output=True, text=True, timeout=120)
        self.assertEqual(0, recovery.returncode, recovery.stderr)
        recorded = json.loads(recovery.stdout)
        if not bound:
            self.assertEqual("uncertain", recorded["status"], recorded)
            self.assertFalse(list(directory.glob(original_phase + "-recovery-*.json")))
            return
        self.assertEqual("recorded", recorded["status"])
        marker = Path(recorded["recovery_path"])
        marker_bytes = marker.read_bytes()
        marker_record = json.loads(marker_bytes)
        self.assertEqual("failed-check", marker_record["failure_kind"])
        self.assertEqual(original_phase, marker_record["prior_phase"])
        self.assertEqual("api", marker_record["repo"])
        if bound:
            status = subprocess.run([*command, "status", "--contract", self.contract, *selection],
                                    cwd=self.project, capture_output=True, text=True, timeout=120)
            self.assertEqual(0, status.returncode, status.stderr)
            diagnosed = json.loads(status.stdout)
            self.assertEqual("resume", diagnosed["diagnosis"]["next_action"], diagnosed)
            self.assertEqual(str(marker), diagnosed["diagnosis"]["evidence"]["preflight_recovery_path"])
            self.assertEqual({"used": 1, "limit": 1, "remaining": 0},
                             diagnosed["diagnosis"]["budgets"]["preflight_recovery_retries"])
        for path, digest in marker_record["artifact_hashes"].items():
            self.assertEqual(digest, hashlib.sha256(Path(path).read_bytes()).hexdigest())
        failed_summary = json.loads((directory / (original_phase + "-stdout")).read_text())
        failed_check = failed_summary["repos"]["api"]["checks"]["env.runtime"]
        self.assertEqual("failed", failed_check["status"])
        self.assertNotEqual(0, failed_check["exit_code"])
        resumed = subprocess.run([*command, "resume", "--contract", self.contract, *selection],
                                 cwd=self.project, capture_output=True, text=True, timeout=120)
        self.assertEqual(0, resumed.returncode, resumed.stderr)
        self.assertEqual("running", json.loads(resumed.stdout)["status"], resumed.stdout)
        until = time.monotonic() + 180
        while time.monotonic() < until:
            history = workflow.history(self.run / "api")
            ready_events = [event for _, _, event in history if event.get("status") == "ready"]
            if ready_events:
                break
            time.sleep(.1)
        else:
            self.fail("Recovered preflight did not reach ready")
        self.assertEqual(original_deadline, (directory / "scheduler-start.json").read_bytes())
        self.assertEqual(original_config, (directory / "supervisor-config.json").read_bytes())
        self.assertEqual(original_end, (self.run / "telemetry" / (original_phase + "-end.json")).read_bytes())
        self.assertEqual(marker_bytes, marker.read_bytes())
        report = json.loads(Path(ready_events[0]["preflight_path"]).read_text())
        retry = report["recovery_retry"]
        self.assertEqual(marker_record["state_sha256"], retry["state_sha256"])
        self.assertEqual(marker_record["state_path"], retry["state_path"])
        self.assertEqual(1, retry["count"])
        self.assertEqual(original_phase + "-retry-1", retry["successful_phase"])
        end = json.loads((self.run / "telemetry" / (retry["successful_phase"] + "-end.json")).read_text())
        self.assertEqual("passed", end["status"])
        self.assertTrue(report["evidence_paths"])
        evidence = [json.loads(Path(path).read_text()) for path in report["evidence_paths"]]
        self.assertIn(("env.runtime", "empirical", "passed"),
                      {(item["criterion_id"], item["kind"], item["status"]) for item in evidence})
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_bound_status_reobserves_original_failed_preflight(self):
        self.c["autonomy"]["technical_retries"] = 0
        self.c["autonomy"]["recovery_retries"] = 1
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "environment is ready", "argv": [sys.executable, "-I", "-B", "-c", "raise SystemExit(1)"]}
        self.c["preflight_checks"]["api"].append({"id": "env.other", "kind": "empirical",
            "verification": "other dependency is ready", "argv": [sys.executable, "-I", "-B", "-c", "print('ready')"]})
        self.save("contract.json", self.c)
        self.move("initialized")
        for index, (cleanup, _, _) in enumerate(self._cleanups):
            if cleanup == self.temp.cleanup:
                del self._cleanups[index]
                break
        else:
            self.fail("Temporary fixture cleanup is missing")
        self.addCleanup(self.cleanup_controller_fixture)
        started = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", started["status"])
        operations = Path(self.contract).parent / "operations"
        config_sha = started["controller_config_sha256"]
        deadline = time.monotonic() + 180
        saved = None
        while time.monotonic() < deadline:
            path = operations / "supervisor-status.json"
            if path.exists():
                candidate = json.loads(path.read_text())
                if candidate.get("status") == "blocked" and candidate.get("stage") == "preflight" and self.controller_locks_free():
                    saved = candidate
                    break
            time.sleep(.1)
        self.assertIsNotNone(saved, "Failed preflight did not settle")
        self.assertFalse((operations / "same-run-recovery.lock").exists())
        self.assertEqual("uncertain", supervisor.status(self.contract)["status"])
        digest = workflow.sha(self.contract)
        with supervisor.runtime.state.controller_binding.scope(Path(self.contract), (), digest):
            self.assertEqual("uncertain", supervisor.status(self.contract)["status"])
            current = supervisor.status(self.contract, expected_config_sha256=config_sha)
        self.assertEqual(saved, current)
        runner = self.project / ".agents/workflows/ship-fix/scripts/ship_run.py"
        repositories = [{"id": name, "path": path} for name, path in self.c["repo_paths"].items()]
        read_policy = {"read_excludes": self.c.get("read_excludes", {}),
                       "inherited_read_policy": self.c.get("inherited_read_policy")}
        command = [sys.executable, "-I", "-B", str(runner), "status", "--contract", self.contract,
                   "--contract-sha256", digest, "--controller-config-sha256", config_sha,
                   "--repositories", json.dumps(repositories), "--read-policy", json.dumps(read_policy)]
        result = subprocess.run(command, cwd=self.project, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, result.returncode, result.stderr)
        cli_status = json.loads(result.stdout)
        self.assertEqual(("blocked", "preflight", saved["phase_id"]),
                         (cli_status["status"], cli_status["stage"], cli_status["phase_id"]))
        passed_log = Path(saved["checks"]["env.other"]["log"]["path"])
        log_bytes = passed_log.read_bytes()
        try:
            passed_log.write_bytes(log_bytes + b"changed")
            with supervisor.runtime.state.controller_binding.scope(Path(self.contract), (), digest):
                altered_log = supervisor.status(self.contract, expected_config_sha256=config_sha)
            self.assertEqual("uncertain", altered_log["status"])
            self.assertEqual(saved, altered_log["last_result"])
        finally:
            passed_log.write_bytes(log_bytes)
        worker_lock = operations / (saved["phase_id"] + ".lock")
        with worker_lock.open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with supervisor.runtime.state.controller_binding.scope(Path(self.contract), (), digest):
                busy = supervisor.status(self.contract, expected_config_sha256=config_sha)
            self.assertEqual("uncertain", busy["status"])
            self.assertEqual(saved, busy["last_result"])
        status_path = operations / "supervisor-status.json"
        status_bytes = status_path.read_bytes()
        try:
            status_path.write_text(json.dumps({**saved, "technical_retries_used": 99}))
            with supervisor.runtime.state.controller_binding.scope(Path(self.contract), (), digest):
                invalid_budget = supervisor.status(self.contract, expected_config_sha256=config_sha)
            self.assertEqual("uncertain", invalid_budget["status"])
            self.assertEqual(99, invalid_budget["last_result"]["technical_retries_used"])
        finally:
            status_path.write_bytes(status_bytes)
        config_path = operations / "supervisor-config.json"
        config_bytes = config_path.read_bytes()
        try:
            config = json.loads(config_bytes)
            config_path.write_text(json.dumps({**config, "host": "claude"}))
            with supervisor.runtime.state.controller_binding.scope(Path(self.contract), (), digest):
                changed_config = supervisor.status(self.contract, expected_config_sha256=config_sha)
            self.assertEqual("uncertain", changed_config["status"])
            self.assertEqual(saved, changed_config["last_result"])
            with (operations / "supervisor.lock").open("rb") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with supervisor.runtime.state.controller_binding.scope(Path(self.contract), (), digest):
                    changed_running = supervisor.status(self.contract, expected_config_sha256=config_sha)
            self.assertEqual("uncertain", changed_running["status"])
            self.assertEqual(saved, changed_running["last_result"])
        finally:
            config_path.write_bytes(config_bytes)
        excluded = ((str(operations), (saved["phase_id"] + "-stdout",)),)
        with supervisor.runtime.state.controller_binding.scope(Path(self.contract), excluded, digest):
            denied = supervisor.status(self.contract, inherited_policy=excluded, expected_config_sha256=config_sha)
        self.assertEqual("uncertain", denied["status"])
        self.assertEqual(saved, denied["last_result"])
        output = operations / (saved["phase_id"] + "-stdout")
        output.write_bytes(output.read_bytes() + b"changed")
        with supervisor.runtime.state.controller_binding.scope(Path(self.contract), (), digest):
            altered = supervisor.status(self.contract, expected_config_sha256=config_sha)
        self.assertEqual("uncertain", altered["status"])
        self.assertEqual(saved, altered["last_result"])

    def test_start_rechecks_terminal_status_under_request_lock(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        observed = {"status": "stopped", "reason": "stop requested", "at": "after"}
        supervisor.journal.publish(directory / "supervisor-status.json", observed)
        (directory / "supervisor.lock").touch(mode=0o600)
        supervisor.journal.publish(directory / "supervisor-stop.json", {"requested": True})
        previous = {"status": "blocked", "reason": "old blocker", "at": "before"}
        with patch.object(supervisor.subprocess, "Popen") as launch:
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable), expected_status=previous)
        self.assertEqual("uncertain", result["status"])
        self.assertEqual(observed, result["last_result"])
        self.assertEqual("observe", result["next_action"])
        launch.assert_not_called()
        self.assertTrue((directory / "supervisor-stop.json").exists())
        lock = os.open(directory / "supervisor.lock", os.O_RDWR)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(lock)

    def test_start_does_not_accept_changed_completion_without_guard_binding(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        completed = {"status": "completed", "reason": "previous result"}
        supervisor.journal.publish(directory / "supervisor-status.json", completed)
        (directory / "supervisor.lock").touch(mode=0o600)
        with patch.object(supervisor.subprocess, "Popen") as launch:
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable),
                                      expected_status={"status": "blocked", "reason": "older result"})
        launch.assert_not_called()
        self.assertEqual("uncertain", result["status"])
        self.assertEqual(completed, result["last_result"])
        self.assert_controller_lock_available(directory)

    def test_start_reconciles_changed_terminal_status_with_live_observation(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        saved = {"status": "blocked", "reason": "previous blocker"}
        current = {"status": "blocked", "stage": "gates", "phase_id": "gate-1",
                   "observation": {"status": "running"}}
        supervisor.journal.publish(directory / "supervisor-status.json", saved)
        (directory / "supervisor.lock").touch(mode=0o600)
        original_read = supervisor.journal.read_at
        reads = []
        def change_on_second_read(parent, name):
            if name == "supervisor-status.json":
                reads.append(True)
                if len(reads) == 2:
                    replacement = directory / "status-replacement.json"
                    replacement.write_text(json.dumps(current))
                    os.replace(replacement, directory / "supervisor-status.json")
            return original_read(parent, name)
        with patch.object(supervisor.journal, "read_at", side_effect=change_on_second_read), \
             patch.object(supervisor.subprocess, "Popen") as launch:
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable),
                                      expected_status={"status": "blocked", "reason": "older blocker"})
        launch.assert_not_called()
        self.assertEqual(2, len(reads))
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("observe", result["next_action"])
        self.assertEqual(current, result["last_result"])
        self.assertEqual(saved, result["previous_status_evidence"])
        self.assertEqual(current, json.loads((directory / "supervisor-status.json").read_text()))
        self.assert_controller_lock_available(directory)

    def test_start_rechecks_new_status_even_when_it_matches_expected(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        saved = {"status": "blocked", "reason": "previous blocker"}
        current = {"status": "blocked", "stage": "gates", "phase_id": "gate-1",
                   "observation": {"status": "running"}}
        supervisor.journal.publish(directory / "supervisor-status.json", saved)
        (directory / "supervisor.lock").touch(mode=0o600)
        original_read = supervisor.journal.read_at
        reads = []
        def replace_on_second_read(parent, name):
            if name == "supervisor-status.json":
                reads.append(True)
                if len(reads) == 2:
                    replacement = directory / "status-replacement.json"
                    replacement.write_text(json.dumps(current))
                    os.replace(replacement, directory / "supervisor-status.json")
            return original_read(parent, name)
        with patch.object(supervisor.journal, "read_at", side_effect=replace_on_second_read), \
             patch.object(supervisor.subprocess, "Popen") as launch:
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable), expected_status=current)
        launch.assert_not_called()
        self.assertEqual(2, len(reads))
        self.assertEqual("uncertain", result["status"])
        self.assertEqual(current, result["last_result"])
        self.assertEqual(saved, result["previous_status_evidence"])
        self.assert_controller_lock_available(directory)

    def test_start_reconciles_changed_terminal_status_with_explicit_uncertainty(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        status_path = directory / "supervisor-status.json"
        saved = {"status": "blocked", "reason": "previous blocker"}
        (directory / "supervisor.lock").touch(mode=0o600)
        original_read = supervisor.journal.read_at
        for field in ("reconciliation_required", "observation_only"):
            with self.subTest(field=field):
                status_path.write_text(json.dumps(saved))
                current = {"status": "completed", field: True}
                reads = []
                def replace_on_second_read(parent, name):
                    if name == "supervisor-status.json":
                        reads.append(True)
                        if len(reads) == 2:
                            replacement = directory / "status-replacement.json"
                            replacement.write_text(json.dumps(current))
                            os.replace(replacement, status_path)
                    return original_read(parent, name)
                with patch.object(supervisor.journal, "read_at", side_effect=replace_on_second_read), \
                     patch.object(supervisor.subprocess, "Popen") as launch:
                    result = supervisor.start(self.project, self.contract, "codex", str(self.executable),
                                              expected_status={"status": "blocked", "reason": "older blocker"})
                launch.assert_not_called()
                self.assertEqual(2, len(reads))
                self.assertEqual("uncertain", result["status"])
                self.assertTrue(result["reconciliation_required"])
                self.assertEqual(current, result["last_result"])
                self.assertEqual(saved, result["previous_status_evidence"])
                self.assert_controller_lock_available(directory)

    def test_start_preserves_status_when_second_read_fails(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        saved = {"status": "blocked", "reason": "previous blocker"}
        supervisor.journal.publish(directory / "supervisor-status.json", saved)
        (directory / "supervisor.lock").touch(mode=0o600)
        original_read = supervisor.journal.read_at
        reads = []
        def fail_second_read(parent, name):
            if name == "supervisor-status.json":
                reads.append(True)
                if len(reads) == 2:
                    raise FileNotFoundError("status disappeared")
            return original_read(parent, name)
        with patch.object(supervisor.journal, "read_at", side_effect=fail_second_read), \
             patch.object(supervisor.subprocess, "Popen") as launch:
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable),
                                      expected_status={"status": "blocked", "reason": "older blocker"})
        launch.assert_not_called()
        self.assertEqual(2, len(reads))
        self.assertEqual("uncertain", result["status"])
        self.assertEqual(saved, result["last_result"])
        self.assert_controller_lock_available(directory)

    def test_start_preserves_status_removed_between_observations(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        recorded = {"status": "blocked", "reason": "previous blocker"}
        supervisor.journal.publish(directory / "supervisor-status.json", recorded)
        (directory / "supervisor.lock").touch(mode=0o600)
        original_read = supervisor.journal.read_at
        def read_then_remove(fd, name):
            result = original_read(fd, name)
            if name == "supervisor-status.json":
                (directory / name).unlink()
            return result
        expected = {"status": "blocked", "reason": "older blocker"}
        with patch.object(supervisor.journal, "read_at", side_effect=read_then_remove), \
             patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable), expected_status=expected)
        launch.assert_not_called()
        self.assertEqual("uncertain", result["status"])
        self.assertEqual(recorded, result["last_result"])
        self.assertIsNone(result["current_status_evidence"])
        self.assertEqual(expected, result["expected_status_evidence"])

    def test_missing_request_lock_is_not_reported_as_not_started(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        with patch.object(supervisor, "verify_request_lock", side_effect=FileNotFoundError("lock removed")):
            with self.assertRaisesRegex(FileNotFoundError, "lock removed"):
                supervisor.status(self.contract)

    def test_stop_does_not_replace_missing_saved_controller_lock(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        recorded = {"status": "blocked", "stage": "preflight", "reason": "previous blocker"}
        supervisor.journal.publish(directory / "supervisor-status.json", recorded)
        result = supervisor.stop(self.contract)
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("observe", result["next_action"])
        self.assertEqual(recorded, result["last_result"])
        self.assertFalse((directory / "supervisor.lock").exists())
        self.assertFalse((directory / "supervisor-stop.json").exists())

    def test_stop_reports_possible_existing_request_when_control_lock_unavailable(self):
        for error in (TimeoutError("busy"), OSError("unavailable"), ValueError("replaced")):
            with self.subTest(error=type(error).__name__), \
                 patch.object(supervisor, "acquire_request_lock", side_effect=error):
                result = supervisor.stop(self.contract)
            self.assertEqual("uncertain", result["status"])
            self.assertTrue(result["stop_request_may_exist"])
            self.assertTrue(result["reconciliation_required"])
            self.assertEqual("observe", result["next_action"])

    def test_stop_during_first_start_validation_prevents_controller_launch(self):
        entered, release = threading.Event(), threading.Event()
        def wait_for_stop(*_args, **_kwargs):
            entered.set()
            if not release.wait(10):
                raise TimeoutError("Stop was not observed")
        with patch.object(supervisor.schedule.review, "ensure_models", side_effect=wait_for_stop), \
             patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected launch")) as launch, \
             ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(supervisor.start, self.project, self.contract, "codex", str(self.executable))
            try:
                self.assertTrue(entered.wait(10), "First-start validation did not begin")
                stopped = supervisor.stop(self.contract)
                self.assertEqual("stopping", stopped["status"])
                self.assertTrue(stopped["stop_request_may_exist"])
            finally:
                release.set()
            result = future.result(timeout=10)
        launch.assert_not_called()
        self.assertEqual("stopped", result["status"])
        operations = Path(self.contract).parent / "operations"
        self.assertTrue((operations / "supervisor-stop.json").is_file())
        self.assertFalse((operations / "supervisor.lock").exists())
        self.assertEqual("stopped", supervisor.status(self.contract)["status"])
        status = subprocess.run([sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                                 "status", "--contract", self.contract], cwd=self.project, capture_output=True, text=True, timeout=30)
        self.assertEqual(0, status.returncode, status.stderr)
        self.assertEqual("start", json.loads(status.stdout)["diagnosis"]["next_action"])
        original_deadline = (operations / "scheduler-start.json").read_bytes()
        for index, (cleanup, _, _) in enumerate(self._cleanups):
            if cleanup == self.temp.cleanup:
                del self._cleanups[index]
                break
        self.addCleanup(self.cleanup_controller_fixture)
        with patch.object(supervisor.schedule.review, "ensure_models"):
            resumed = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", resumed["status"], resumed)
        self.assertEqual(original_deadline, (operations / "scheduler-start.json").read_bytes())

    def test_stop_is_recorded_when_first_start_validation_fails(self):
        entered, release = threading.Event(), threading.Event()
        def fail_after_stop(*_args, **_kwargs):
            entered.set()
            if not release.wait(30):
                raise TimeoutError("Stop was not observed")
            raise ValueError("Model configuration is unavailable")
        with patch.object(supervisor.schedule.review, "ensure_models", side_effect=fail_after_stop), \
             patch.object(supervisor.subprocess, "Popen") as launch, ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(supervisor.start, self.project, self.contract, "codex", str(self.executable))
            try:
                self.assertTrue(entered.wait(30))
                self.assertEqual("stopping", supervisor.stop(self.contract)["status"])
            finally:
                release.set()
            result = future.result(timeout=30)
        launch.assert_not_called()
        self.assertEqual("stopped", result["status"], result)
        self.assertEqual("stopped", supervisor.status(self.contract)["status"])

    def test_stop_during_process_creation_prevents_controller_dispatch(self):
        entered, release = threading.Event(), threading.Event()
        original_popen = supervisor.subprocess.Popen
        def delayed_launch(*args, **kwargs):
            entered.set()
            if not release.wait(30):
                raise TimeoutError("Stop was not observed")
            return original_popen(*args, **kwargs)
        with patch.object(supervisor.schedule.review, "ensure_models"), \
             patch.object(supervisor.subprocess, "Popen", side_effect=delayed_launch), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(supervisor.start, self.project, self.contract, "codex", str(self.executable))
            try:
                self.assertTrue(entered.wait(30), "Controller launch did not begin")
                stopped = supervisor.stop(self.contract)
                self.assertEqual("stopping", stopped["status"], stopped)
            finally:
                release.set()
            result = future.result(timeout=30)
        self.assertEqual("stopped", result["status"], result)
        operations = self.run / "operations"
        self.assertTrue((operations / "supervisor-stop.json").exists())
        launch = json.loads((operations / "supervisor-launch/result-1.json").read_text())
        self.assertEqual("cancelled", launch["outcome"])
        self.assertEqual("stopped", supervisor.status(self.contract)["status"])
        self.assertFalse(list((self.run / "telemetry").glob("*-start.json")))
        for index, (cleanup, _, _) in enumerate(self._cleanups):
            if cleanup == self.temp.cleanup:
                del self._cleanups[index]
                break
        self.addCleanup(self.cleanup_controller_fixture)
        command = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "resume",
                   "--contract", self.contract, "--contract-sha256", workflow.sha(self.contract),
                   "--controller-config-sha256", result["controller_config_sha256"],
                   "--repositories", json.dumps([{"id": name, "path": path} for name, path in self.c["repo_paths"].items()]),
                   "--read-policy", json.dumps({"read_excludes": self.c.get("read_excludes", {}),
                                               "inherited_read_policy": self.c.get("inherited_read_policy")})]
        resumed = subprocess.run(command, cwd=self.project, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, resumed.returncode, resumed.stderr)
        self.assertEqual("running", json.loads(resumed.stdout)["status"], resumed.stdout)

    def test_stop_after_configuration_publication_records_cancellation(self):
        published, release = threading.Event(), threading.Event()
        original_publish = supervisor.journal.publish_at
        def delayed_publish(directory, name, *args, **kwargs):
            result = original_publish(directory, name, *args, **kwargs)
            if name == "supervisor-config.json":
                published.set()
                if not release.wait(30):
                    raise TimeoutError("Stop was not observed")
            return result
        with patch.object(supervisor.schedule.review, "ensure_models"), \
             patch.object(supervisor.journal, "publish_at", side_effect=delayed_publish), \
             patch.object(supervisor.subprocess, "Popen") as launch, ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(supervisor.start, self.project, self.contract, "codex", str(self.executable))
            try:
                self.assertTrue(published.wait(30))
                self.assertEqual("stopping", supervisor.stop(self.contract)["status"])
            finally:
                release.set()
            result = future.result(timeout=30)
        launch.assert_not_called()
        self.assertEqual("stopped", result["status"], result)
        operations = self.run / "operations"
        self.assertEqual("cancelled", json.loads((operations / "supervisor-launch/result-1.json").read_text())["outcome"])
        self.assertEqual("stopped", supervisor.status(self.contract)["status"])
        for index, (cleanup, _, _) in enumerate(self._cleanups):
            if cleanup == self.temp.cleanup:
                del self._cleanups[index]
                break
        self.addCleanup(self.cleanup_controller_fixture)
        with patch.object(supervisor.schedule.review, "ensure_models"):
            resumed = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", resumed["status"], resumed)

    def test_confirmed_first_spawn_failure_can_retry_same_run(self):
        for index, (cleanup, _, _) in enumerate(self._cleanups):
            if cleanup == self.temp.cleanup:
                del self._cleanups[index]
                break
        self.addCleanup(self.cleanup_controller_fixture)
        with patch.object(supervisor.schedule.review, "ensure_models"), \
             patch.object(supervisor.subprocess, "Popen", side_effect=OSError(errno.EAGAIN, "temporary process limit")):
            failed = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("blocked", failed["status"], failed)
        operations = self.run / "operations"
        deadline = (operations / "scheduler-start.json").read_bytes()
        self.assertEqual("failed", json.loads((operations / "supervisor-launch/result-1.json").read_text())["outcome"])
        self.assertEqual("interrupted", supervisor.status(self.contract)["status"])
        with patch.object(supervisor.schedule.review, "ensure_models"):
            resumed = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", resumed["status"], resumed)
        self.assertEqual(deadline, (operations / "scheduler-start.json").read_bytes())

    def test_confirmed_spawn_failure_respects_exhausted_controller_budget(self):
        self.c["autonomy"]["technical_retries"] = 0
        self.save("contract.json", self.c)
        with patch.object(supervisor.schedule.review, "ensure_models"), \
             patch.object(supervisor.subprocess, "Popen", side_effect=OSError(errno.EAGAIN, "temporary process limit")):
            failed = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual(("blocked", "inspect-evidence", 0, 0), (failed["status"], failed["next_action"],
                         failed["controller_retries_used"], failed["controller_retries_limit"]))
        self.assertEqual("blocked", supervisor.status(self.contract)["status"])
        with patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected retry")) as launch:
            again = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual("blocked", again["status"], again)

    def test_spawn_failure_shares_existing_controller_recovery_budget(self):
        self.c["autonomy"]["technical_retries"] = 1
        self.save("contract.json", self.c)
        budget = supervisor.load("controller_recovery")
        first = budget.record(self.contract, workflow.sha(self.contract), RuntimeError("earlier controller error"),
                              workflow=supervisor.workflow, journal=supervisor.journal, runtime=supervisor.runtime)
        self.assertEqual(("running", 1), (first["status"], first["controller_retries_used"]))
        with patch.object(supervisor.schedule.review, "ensure_models"), \
             patch.object(supervisor.subprocess, "Popen", side_effect=OSError(errno.EAGAIN, "temporary process limit")):
            failed = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual(("blocked", "inspect-evidence", 1, 1), (failed["status"], failed["next_action"],
                         failed["controller_retries_used"], failed["controller_retries_limit"]))
        self.assertEqual("blocked", supervisor.status(self.contract)["status"])

    def test_stop_does_not_assume_replaced_legacy_lock_is_inactive(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        recorded = {"status": "blocked", "stage": "preflight", "reason": "previous blocker"}
        supervisor.journal.publish(directory / "supervisor-status.json", recorded)
        path = directory / "supervisor.lock"
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path.unlink()
            path.touch(mode=0o600)
            (directory / "supervisor-guard.lock").touch(mode=0o600)
            result = supervisor.stop(self.contract)
        finally:
            os.close(descriptor)
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("observe", result["next_action"])
        self.assertEqual(recorded, result["last_result"])
        self.assertFalse((directory / "supervisor-stop.json").exists())

    def test_stop_reports_unreadable_lock_evidence_as_uncertain(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        original_exists = supervisor.journal.exists_at
        def guarded_exists(parent, name):
            if name == "supervisor.lock":
                raise ValueError("Lock path was replaced")
            return original_exists(parent, name)
        with patch.object(supervisor.journal, "exists_at", side_effect=guarded_exists):
            result = supervisor.stop(self.contract)
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("observe", result["next_action"])
        self.assertFalse((directory / "supervisor.lock").exists())

    def test_controller_lock_open_failure_is_reported_as_uncertain(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        recorded = {"status": "blocked", "stage": "preflight", "reason": "previous blocker"}
        supervisor.journal.publish(directory / "supervisor-status.json", recorded)
        (directory / "supervisor.lock").touch(mode=0o600)
        original_open = os.open
        denied = []
        def guarded_open(path, flags, *args, **kwargs):
            if path == "supervisor.lock" and kwargs.get("dir_fd") is not None:
                denied.append(True)
                raise PermissionError("Controller lock unavailable")
            return original_open(path, flags, *args, **kwargs)
        with patch.object(supervisor.os, "open", side_effect=guarded_open):
            result = supervisor.status(self.contract)
        self.assertEqual([True], denied)
        self.assertEqual("uncertain", result["status"])
        self.assertEqual(recorded, result["last_result"])

    def test_start_controller_lock_open_failure_is_reported_as_uncertain(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        recorded = {"status": "blocked", "stage": "preflight", "reason": "previous blocker"}
        supervisor.journal.publish(directory / "supervisor-status.json", recorded)
        (directory / "supervisor.lock").touch(mode=0o600)
        original_lock_file = supervisor.lock_file
        denied = []
        def guarded_lock(parent, name, **kwargs):
            if name == "supervisor.lock":
                denied.append(True)
                raise PermissionError("Controller lock unavailable")
            return original_lock_file(parent, name, **kwargs)
        with patch.object(supervisor, "lock_file", side_effect=guarded_lock), \
             patch.object(supervisor.subprocess, "Popen") as launch:
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual([True], denied)
        self.assertEqual("uncertain", result["status"])
        self.assertEqual(recorded, result["last_result"])
        launch.assert_not_called()

    def test_interrupted_start_releases_request_lock(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        original_exists = supervisor.journal.exists_at
        def interrupt_control_check(parent, name):
            if name == "supervisor-control.lock":
                raise KeyboardInterrupt()
            return original_exists(parent, name)
        with patch.object(supervisor.journal, "exists_at", side_effect=interrupt_control_check):
            with self.assertRaises(KeyboardInterrupt):
                supervisor.start(self.project, self.contract, "codex", str(self.executable))
        descriptor = os.open(directory / "supervisor-request.lock", os.O_RDWR | os.O_NOFOLLOW)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(descriptor)

    def test_lock_file_closes_descriptor_when_fstat_fails(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor.lock").touch(mode=0o600)
        descriptors = []
        def fail_fstat(descriptor):
            descriptors.append(descriptor)
            raise OSError("Unable to inspect lock")
        with supervisor.workflow.state.open_directory(directory) as parent:
            with patch.object(supervisor.os, "fstat", side_effect=fail_fstat):
                with self.assertRaisesRegex(OSError, "Unable to inspect lock"):
                    supervisor.lock_file(parent, "supervisor.lock", create=False)
        self.assertEqual(1, len(descriptors))
        with self.assertRaises(OSError):
            os.fstat(descriptors[0])

    def test_stop_requests_live_controller_but_reports_missing_guard(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        recorded = {"status": "blocked", "stage": "preflight", "reason": "previous blocker"}
        supervisor.journal.publish(directory / "supervisor-status.json", recorded)
        descriptor = os.open(directory / "supervisor.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = supervisor.stop(self.contract)
        finally:
            os.close(descriptor)
        self.assertEqual("stopping", result["status"])
        self.assertTrue(result["reconciliation_required"])
        self.assertEqual("observe", result["next_action"])
        self.assertEqual(recorded, result["last_result"])
        self.assertTrue((directory / "supervisor-stop.json").exists())
        self.assertFalse((directory / "supervisor-guard.lock").exists())

    def test_stop_refuses_conflicting_guard_binding_for_live_controller(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        controller = os.open(directory / "supervisor.lock", os.O_CREAT | os.O_RDWR, 0o600)
        guard_path = directory / "supervisor-guard.lock"
        guard_path.touch(mode=0o600)
        info = guard_path.stat()
        supervisor.journal.publish(directory / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": info.st_dev, "inode": info.st_ino + 1})
        try:
            fcntl.flock(controller, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(supervisor, "publish_stop") as publish:
                result = supervisor.stop(self.contract)
        finally:
            os.close(controller)
        publish.assert_not_called()
        self.assertEqual("uncertain", result["status"])
        self.assertFalse(result["stop_request_may_exist"])

    def test_stop_reports_uncertain_when_request_publication_fails(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        recorded = {"status": "blocked", "stage": "preflight", "reason": "previous blocker"}
        supervisor.journal.publish(directory / "supervisor-status.json", recorded)
        descriptor = os.open(directory / "supervisor.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(supervisor, "publish_stop", side_effect=ValueError("publication changed")) as publish:
                result = supervisor.stop(self.contract)
        finally:
            os.close(descriptor)
        publish.assert_called_once()
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("observe", result["next_action"])
        self.assertEqual(recorded, result["last_result"])
        self.assertTrue(result["stop_request_may_exist"])

    def test_stop_does_not_replace_missing_saved_guard_lock(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        recorded = {"status": "blocked", "stage": "preflight", "reason": "previous blocker"}
        supervisor.journal.publish(directory / "supervisor-status.json", recorded)
        (directory / "supervisor.lock").touch(mode=0o600)
        result = supervisor.stop(self.contract)
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("observe", result["next_action"])
        self.assertEqual(recorded, result["last_result"])
        self.assertFalse((directory / "supervisor-guard.lock").exists())
        self.assertFalse((directory / "supervisor-stop.json").exists())

    def test_status_does_not_replace_missing_saved_guard_lock(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        recorded = {"status": "blocked", "stage": "preflight", "reason": "previous blocker"}
        supervisor.journal.publish(directory / "supervisor-status.json", recorded)
        (directory / "supervisor.lock").touch(mode=0o600)
        result = supervisor.status(self.contract)
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("observe", result["next_action"])
        self.assertEqual(recorded, result["last_result"])
        self.assertFalse((directory / "supervisor-guard.lock").exists())

    def test_status_accepts_legacy_config_without_guard_identity(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        for name in ("supervisor.lock", "supervisor-control.lock", "supervisor-guard.lock"):
            (directory / name).touch(mode=0o600)
        controller = (directory / "supervisor.lock").stat()
        control = (directory / "supervisor-control.lock").stat()
        config = {"schema_version": 1, "project_root": str(self.project), "contract_path": str(self.contract),
                  "contract_sha256": workflow.sha(self.contract), "host": "codex", "executable": str(self.executable),
                  "lock_device": controller.st_dev, "lock_inode": controller.st_ino,
                  "control_device": control.st_dev, "control_inode": control.st_ino}
        supervisor.journal.publish(directory / "supervisor-config.json", config)
        saved = {"status": "blocked", "stage": "preflight", "reason": "legacy blocker"}
        supervisor.journal.publish(directory / "supervisor-status.json", saved)
        self.assertEqual(saved, supervisor.status(self.contract))
        self.assertFalse((directory / "supervisor-guard-binding.json").exists())

    def test_start_does_not_replace_missing_saved_guard_lock(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        recorded = {"status": "blocked", "stage": "preflight", "reason": "previous blocker"}
        supervisor.journal.publish(directory / "supervisor-status.json", recorded)
        (directory / "supervisor.lock").touch(mode=0o600)
        with patch.object(supervisor.subprocess, "Popen") as launch:
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("uncertain", result["status"])
        self.assertEqual(recorded, result["last_result"])
        self.assertFalse((directory / "supervisor-guard.lock").exists())
        launch.assert_not_called()

    def test_status_reports_uncertainty_when_request_lock_is_busy(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        with patch.object(supervisor, "acquire_request_lock", side_effect=TimeoutError("Supervisor request lock is busy")):
            self.assertEqual("uncertain", supervisor.status(self.contract)["status"])

    def test_status_reports_uncertainty_while_start_holds_control_lock(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        controller_path = directory / "supervisor.lock"
        controller_path.touch(mode=0o600)
        control_path = directory / "supervisor-control.lock"
        control_path.touch(mode=0o600)
        guard_path = directory / "supervisor-guard.lock"
        guard_path.touch(mode=0o600)
        guard_info = guard_path.stat()
        supervisor.journal.publish(directory / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": guard_info.st_dev, "inode": guard_info.st_ino})
        controller_info, control_info = controller_path.stat(), control_path.stat()
        supervisor.journal.publish(directory / "supervisor-config.json",
                                   {"lock_device": controller_info.st_dev, "lock_inode": controller_info.st_ino,
                                    "control_device": control_info.st_dev, "control_inode": control_info.st_ino,
                                    "guard_device": guard_info.st_dev, "guard_inode": guard_info.st_ino})
        supervisor.journal.publish(directory / "supervisor-status.json", {"status": "blocked", "reason": "earlier blocker"})
        descriptor = os.open(control_path, os.O_RDWR)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            current = supervisor.status(self.contract)
            self.assertEqual("uncertain", current["status"])
            self.assertEqual("Supervisor control operation is in progress", current["reason"])
            self.assertEqual("earlier blocker", current["last_result"]["reason"])
        finally:
            os.close(descriptor)

    def test_status_preserves_evidence_when_control_observation_fails(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        info = os.fstat(lock)
        config.update(lock_device=info.st_dev, lock_inode=info.st_ino)
        self.bind_fixture_guard(directory, config)
        recorded = {"status": "blocked", "stage": "preflight", "reason": "previous blocker"}
        supervisor.journal.publish(directory / "supervisor-status.json", recorded)
        with patch.object(supervisor, "control_in_progress", side_effect=OSError("control lock unavailable")) as observe:
            result = supervisor.status(self.contract)
        observe.assert_called_once()
        self.assertEqual("uncertain", result["status"])
        self.assertEqual("observe", result["next_action"])
        self.assertEqual(recorded, result["last_result"])

    def test_status_does_not_ignore_missing_saved_control_lock(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        controller_path = directory / "supervisor.lock"
        controller_path.touch(mode=0o600)
        info = controller_path.stat()
        self.bind_fixture_guard(directory, {"lock_device": info.st_dev, "lock_inode": info.st_ino})
        recorded = {"status": "blocked", "stage": "preflight", "reason": "previous blocker"}
        supervisor.journal.publish(directory / "supervisor-status.json", recorded)
        result = supervisor.status(self.contract)
        self.assertEqual("uncertain", result["status"])
        self.assertEqual(recorded, result["last_result"])
        self.assertEqual("observe", result["next_action"])
        self.assertFalse((directory / "supervisor-control.lock").exists())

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

    def test_guard_binding_alone_prevents_not_started_claim(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        supervisor.journal.publish(directory / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": 1, "inode": 2})
        for operation in (supervisor.status, supervisor.stop):
            with self.subTest(operation=operation.__name__):
                result = operation(self.contract)
                self.assertEqual("uncertain", result["status"])
                self.assertFalse((directory / "supervisor.lock").exists())

    def test_stop_request_alone_prevents_fresh_controller_claim(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        stop_path = directory / "supervisor-stop.json"
        supervisor.journal.publish(stop_path, {"requested_at": "2026-01-01T00:00:00+00:00"})
        original = stop_path.read_bytes()
        with patch.object(supervisor.subprocess, "Popen") as launch:
            started = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        observed = supervisor.status(self.contract)
        stopped = supervisor.stop(self.contract)
        for result in (started, observed, stopped):
            self.assertEqual("uncertain", result["status"])
            self.assertTrue(result["reconciliation_required"])
        self.assertTrue(stopped["stop_request_may_exist"])
        self.assertEqual(original, stop_path.read_bytes())
        for name in ("supervisor.lock", "supervisor-control.lock", "supervisor-guard.lock"):
            self.assertFalse((directory / name).exists())

    def test_guard_only_is_not_reported_as_not_started_or_replaced(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        descriptor = os.open(directory / "supervisor-guard.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            original_guard = os.fstat(descriptor)
            observed = supervisor.status(self.contract)
            with patch.object(supervisor.subprocess, "Popen") as launch:
                started = supervisor.start(self.project, self.contract, "codex", str(self.executable))
            stopped = supervisor.stop(self.contract)
            self.assertTrue(os.path.samestat(original_guard, os.stat(directory / "supervisor-guard.lock")))
        finally:
            os.close(descriptor)
        launch.assert_not_called()
        self.assertEqual("uncertain", observed["status"])
        self.assertEqual("observe", observed["next_action"])
        self.assertEqual("uncertain", started["status"])
        self.assertEqual("stopping", stopped["status"])
        self.assertTrue(stopped["reconciliation_required"])
        self.assertTrue((directory / "supervisor-stop.json").exists())
        self.assertFalse((directory / "supervisor.lock").exists())
        self.assertFalse((directory / "supervisor-control.lock").exists())

    def test_stop_before_first_start_does_not_create_controller_locks(self):
        directory = Path(self.contract).parent / "operations"
        self.assertEqual("not-running", supervisor.stop(self.contract)["status"])
        for name in ("supervisor.lock", "supervisor-control.lock", "supervisor-guard.lock"):
            self.assertFalse((directory / name).exists())
        process = Mock(pid=4321)
        process.stdin = Mock()
        with patch.object(supervisor.schedule.review, "ensure_models"), \
             patch.object(supervisor.subprocess, "Popen", return_value=process) as launch:
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_called_once()
        self.assertEqual("running", result["status"])

    def test_start_does_not_replace_missing_legacy_control_lock(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        supervisor.journal.publish(directory / "supervisor-config.json", {"host": "codex"})
        with patch.object(supervisor.subprocess, "Popen") as launch:
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["reconciliation_required"])
        self.assertFalse((directory / "supervisor-control.lock").exists())

    def test_guard_only_stop_publication_error_requires_reconciliation(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        descriptor = os.open(directory / "supervisor-guard.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(supervisor, "publish_stop", side_effect=OSError("publication failed")) as publish:
                result = supervisor.stop(self.contract)
        finally:
            os.close(descriptor)
        publish.assert_called_once()
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["reconciliation_required"])
        self.assertTrue(result["stop_request_may_exist"])
        self.assertFalse((directory / "supervisor.lock").exists())

    def test_guard_only_stop_uses_config_identity_without_binding_file(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        descriptor = os.open(directory / "supervisor-guard.lock", os.O_CREAT | os.O_RDWR, 0o600)
        info = os.fstat(descriptor)
        supervisor.journal.publish(directory / "supervisor-config.json",
                                   {"guard_device": info.st_dev, "guard_inode": info.st_ino})
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = supervisor.stop(self.contract)
        finally:
            os.close(descriptor)
        self.assertEqual("stopping", result["status"])
        self.assertTrue(result["reconciliation_required"])
        self.assertTrue((directory / "supervisor-stop.json").exists())
        self.assertFalse((directory / "supervisor.lock").exists())

    def test_stop_requests_unbound_live_guard_with_free_controller_lock(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        recorded = {"status": "blocked", "stage": "preflight", "reason": "previous blocker"}
        supervisor.journal.publish(directory / "supervisor-status.json", recorded)
        (directory / "supervisor.lock").touch(mode=0o600)
        descriptor = os.open(directory / "supervisor-guard.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = supervisor.stop(self.contract)
        finally:
            os.close(descriptor)
        self.assertEqual("stopping", result["status"])
        self.assertTrue(result["reconciliation_required"])
        self.assertEqual(recorded, result["last_result"])
        self.assertTrue((directory / "supervisor-stop.json").exists())

    def test_stop_refuses_unbound_guard_with_conflicting_saved_binding(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor.lock").touch(mode=0o600)
        descriptor = os.open(directory / "supervisor-guard.lock", os.O_CREAT | os.O_RDWR, 0o600)
        info = os.fstat(descriptor)
        supervisor.journal.publish(directory / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": info.st_dev, "inode": info.st_ino + 1})
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(supervisor, "publish_stop") as publish:
                result = supervisor.stop(self.contract)
        finally:
            os.close(descriptor)
        publish.assert_not_called()
        self.assertEqual("uncertain", result["status"])
        self.assertFalse(result["stop_request_may_exist"])

    def test_stop_refuses_unbound_guard_with_conflicting_config_identity(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        controller_path = directory / "supervisor.lock"
        controller_path.touch(mode=0o600)
        controller_info = controller_path.stat()
        descriptor = os.open(directory / "supervisor-guard.lock", os.O_CREAT | os.O_RDWR, 0o600)
        guard_info = os.fstat(descriptor)
        supervisor.journal.publish(directory / "supervisor-config.json",
                                   {"lock_device": controller_info.st_dev, "lock_inode": controller_info.st_ino,
                                    "guard_device": guard_info.st_dev, "guard_inode": guard_info.st_ino + 1})
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(supervisor, "publish_stop") as publish:
                result = supervisor.stop(self.contract)
        finally:
            os.close(descriptor)
        publish.assert_not_called()
        self.assertEqual("uncertain", result["status"])
        self.assertFalse(result["stop_request_may_exist"])

    def test_stop_reports_existing_request_when_guard_precheck_fails(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor.lock").touch(mode=0o600)
        stop_path = directory / "supervisor-stop.json"
        supervisor.journal.publish(stop_path, {"requested_at": "2026-01-01T00:00:00+00:00"})
        original = stop_path.read_bytes()
        descriptor = os.open(directory / "supervisor-guard.lock", os.O_CREAT | os.O_RDWR, 0o600)
        info = os.fstat(descriptor)
        supervisor.journal.publish(directory / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": info.st_dev, "inode": info.st_ino + 1})
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(supervisor, "publish_stop") as publish:
                result = supervisor.stop(self.contract)
        finally:
            os.close(descriptor)
        publish.assert_not_called()
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["stop_request_may_exist"])
        self.assertEqual(original, stop_path.read_bytes())

    def test_unbound_guard_stop_reports_possible_publication_after_error(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor.lock").touch(mode=0o600)
        supervisor.journal.publish(directory / "supervisor-status.json", {"status": "blocked", "reason": "previous blocker"})
        descriptor = os.open(directory / "supervisor-guard.lock", os.O_CREAT | os.O_RDWR, 0o600)
        actual_publish = supervisor.publish_stop
        def publish_then_fail(*args, **kwargs):
            actual_publish(*args, **kwargs)
            raise OSError("publication response lost")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(supervisor, "publish_stop", side_effect=publish_then_fail):
                result = supervisor.stop(self.contract)
        finally:
            os.close(descriptor)
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["stop_request_may_exist"])
        self.assertTrue((directory / "supervisor-stop.json").exists())

    def test_guard_only_stop_refuses_replaced_guard_before_publication(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        guard_path = directory / "supervisor-guard.lock"
        descriptor = os.open(guard_path, os.O_CREAT | os.O_RDWR, 0o600)
        verify = supervisor.verify_available_guard
        calls = []
        def verify_then_replace(parent, guard, **kwargs):
            verify(parent, guard, **kwargs)
            calls.append(True)
            if len(calls) == 1:
                guard_path.unlink()
                guard_path.touch(mode=0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(supervisor, "verify_available_guard", side_effect=verify_then_replace), \
                 patch.object(supervisor, "publish_stop") as publish:
                result = supervisor.stop(self.contract)
        finally:
            os.close(descriptor)
        publish.assert_not_called()
        self.assertEqual([True], calls)
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["reconciliation_required"])
        self.assertFalse((directory / "supervisor.lock").exists())

    def test_guard_only_stop_rechecks_identity_at_publication_link(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        guard_path = directory / "supervisor-guard.lock"
        descriptor = os.open(guard_path, os.O_CREAT | os.O_RDWR, 0o600)
        original_publish = supervisor.journal.publish_at
        callbacks = []
        def inject_before_link(parent, name, value, **kwargs):
            if name == "supervisor-stop.json":
                check = kwargs["before_link"]
                def replace_then_check():
                    callbacks.append(True)
                    guard_path.unlink()
                    guard_path.touch(mode=0o600)
                    check()
                kwargs["before_link"] = replace_then_check
            return original_publish(parent, name, value, **kwargs)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(supervisor.journal, "publish_at", side_effect=inject_before_link):
                result = supervisor.stop(self.contract)
        finally:
            os.close(descriptor)
        self.assertEqual([True], callbacks)
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["stop_request_may_exist"])
        self.assertFalse((directory / "supervisor-stop.json").exists())
        self.assertFalse((directory / "supervisor.lock").exists())

    def test_guard_only_stop_rechecks_new_binding_at_publication_link(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        guard_path = directory / "supervisor-guard.lock"
        descriptor = os.open(guard_path, os.O_CREAT | os.O_RDWR, 0o600)
        original_publish = supervisor.journal.publish_at
        callbacks = []
        def inject_before_link(parent, name, value, **kwargs):
            if name == "supervisor-stop.json":
                check = kwargs["before_link"]
                def add_binding_then_check():
                    callbacks.append(True)
                    (directory / "supervisor-guard-binding.json").write_text(json.dumps({"schema_version": 1, "device": 1, "inode": 2}))
                    check()
                kwargs["before_link"] = add_binding_then_check
            return original_publish(parent, name, value, **kwargs)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(supervisor.journal, "publish_at", side_effect=inject_before_link):
                result = supervisor.stop(self.contract)
        finally:
            os.close(descriptor)
        self.assertEqual([True], callbacks)
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["stop_request_may_exist"])
        self.assertFalse((directory / "supervisor-stop.json").exists())

    def test_bound_guard_stop_rechecks_removed_evidence_at_publication_link(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        controller_path = directory / "supervisor.lock"
        controller_path.touch(mode=0o600)
        controller_info = controller_path.stat()
        descriptor = os.open(directory / "supervisor-guard.lock", os.O_CREAT | os.O_RDWR, 0o600)
        guard_info = os.fstat(descriptor)
        supervisor.journal.publish(directory / "supervisor-config.json",
                                   {"lock_device": controller_info.st_dev, "lock_inode": controller_info.st_ino,
                                    "guard_device": guard_info.st_dev, "guard_inode": guard_info.st_ino})
        supervisor.journal.publish(directory / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": guard_info.st_dev, "inode": guard_info.st_ino})
        original_publish = supervisor.journal.publish_at
        callbacks = []
        def inject_before_link(parent, name, value, **kwargs):
            if name == "supervisor-stop.json":
                check = kwargs["before_link"]
                def remove_evidence_then_check():
                    callbacks.append(True)
                    (directory / "supervisor-config.json").unlink()
                    (directory / "supervisor-guard-binding.json").unlink()
                    check()
                kwargs["before_link"] = remove_evidence_then_check
            return original_publish(parent, name, value, **kwargs)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(supervisor.journal, "publish_at", side_effect=inject_before_link):
                result = supervisor.stop(self.contract)
        finally:
            os.close(descriptor)
        self.assertEqual([True], callbacks)
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["stop_request_may_exist"])
        self.assertFalse((directory / "supervisor-stop.json").exists())

    def test_stop_refuses_binding_removed_after_initial_snapshot(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        controller_path = directory / "supervisor.lock"
        controller_path.touch(mode=0o600)
        controller_info = controller_path.stat()
        descriptor = os.open(directory / "supervisor-guard.lock", os.O_CREAT | os.O_RDWR, 0o600)
        guard_info = os.fstat(descriptor)
        supervisor.journal.publish(directory / "supervisor-config.json",
                                   {"lock_device": controller_info.st_dev, "lock_inode": controller_info.st_ino,
                                    "guard_device": guard_info.st_dev, "guard_inode": guard_info.st_ino})
        binding = directory / "supervisor-guard-binding.json"
        supervisor.journal.publish(binding, {"schema_version": 1, "device": guard_info.st_dev, "inode": guard_info.st_ino})
        original_exists = supervisor.journal.exists_at
        calls = []
        def remove_on_second_check(parent, name):
            if name == "supervisor-guard-binding.json":
                calls.append(True)
                if len(calls) == 2:
                    binding.unlink()
            return original_exists(parent, name)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(supervisor.journal, "exists_at", side_effect=remove_on_second_check), \
                 patch.object(supervisor, "publish_stop") as publish:
                result = supervisor.stop(self.contract)
        finally:
            os.close(descriptor)
        publish.assert_not_called()
        self.assertEqual(2, len(calls))
        self.assertEqual("uncertain", result["status"])
        self.assertFalse((directory / "supervisor-stop.json").exists())

    def test_stop_without_guard_rechecks_new_binding_at_publication_link(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        descriptor = os.open(directory / "supervisor.lock", os.O_CREAT | os.O_RDWR, 0o600)
        original_publish = supervisor.journal.publish_at
        callbacks = []
        def inject_before_link(parent, name, value, **kwargs):
            if name == "supervisor-stop.json":
                check = kwargs["before_link"]
                def add_binding_then_check():
                    callbacks.append(True)
                    (directory / "supervisor-guard-binding.json").write_text(json.dumps({"schema_version": 1, "device": 1, "inode": 2}))
                    check()
                kwargs["before_link"] = add_binding_then_check
            return original_publish(parent, name, value, **kwargs)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(supervisor.journal, "publish_at", side_effect=inject_before_link):
                result = supervisor.stop(self.contract)
        finally:
            os.close(descriptor)
        self.assertEqual([True], callbacks)
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["stop_request_may_exist"])
        self.assertFalse((directory / "supervisor-stop.json").exists())

    def test_bound_guard_stop_reports_no_publication_on_precheck_failure(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        controller_path = directory / "supervisor.lock"
        controller_path.touch(mode=0o600)
        controller_info = controller_path.stat()
        descriptor = os.open(directory / "supervisor-guard.lock", os.O_CREAT | os.O_RDWR, 0o600)
        guard_info = os.fstat(descriptor)
        supervisor.journal.publish(directory / "supervisor-config.json",
                                   {"lock_device": controller_info.st_dev, "lock_inode": controller_info.st_ino,
                                    "guard_device": guard_info.st_dev, "guard_inode": guard_info.st_ino})
        supervisor.journal.publish(directory / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": guard_info.st_dev, "inode": guard_info.st_ino})
        verify = supervisor.verify_available_guard
        calls = []
        def fail_second_check(parent, guard, **kwargs):
            calls.append(True)
            if len(calls) == 2:
                raise ValueError("guard evidence changed")
            return verify(parent, guard, **kwargs)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(supervisor, "verify_available_guard", side_effect=fail_second_check), \
                 patch.object(supervisor, "publish_stop") as publish:
                result = supervisor.stop(self.contract)
        finally:
            os.close(descriptor)
        publish.assert_not_called()
        self.assertEqual(2, len(calls))
        self.assertEqual("uncertain", result["status"])
        self.assertFalse(result["stop_request_may_exist"])

    def test_bound_guard_precheck_failure_reports_existing_stop_request(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        controller_path = directory / "supervisor.lock"
        controller_path.touch(mode=0o600)
        controller_info = controller_path.stat()
        descriptor = os.open(directory / "supervisor-guard.lock", os.O_CREAT | os.O_RDWR, 0o600)
        guard_info = os.fstat(descriptor)
        supervisor.journal.publish(directory / "supervisor-config.json",
                                   {"lock_device": controller_info.st_dev, "lock_inode": controller_info.st_ino,
                                    "guard_device": guard_info.st_dev, "guard_inode": guard_info.st_ino})
        supervisor.journal.publish(directory / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": guard_info.st_dev, "inode": guard_info.st_ino})
        supervisor.journal.publish(directory / "supervisor-stop.json", {"requested_at": "2026-01-01T00:00:00+00:00"})
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(supervisor, "verify_available_guard", side_effect=ValueError("guard changed")), \
                 patch.object(supervisor, "publish_stop") as publish:
                result = supervisor.stop(self.contract)
        finally:
            os.close(descriptor)
        publish.assert_not_called()
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["stop_request_may_exist"])

    def test_status_reconciles_guard_removed_after_final_verification(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        controller_path, guard_path = directory / "supervisor.lock", directory / "supervisor-guard.lock"
        controller_path.touch(mode=0o600)
        guard_path.touch(mode=0o600)
        control_path = directory / "supervisor-control.lock"
        control_path.touch(mode=0o600)
        control_info = control_path.stat()
        controller_info, guard_info = controller_path.stat(), guard_path.stat()
        supervisor.journal.publish(directory / "supervisor-config.json",
                                   {"lock_device": controller_info.st_dev, "lock_inode": controller_info.st_ino,
                                    "control_device": control_info.st_dev, "control_inode": control_info.st_ino,
                                    "guard_device": guard_info.st_dev, "guard_inode": guard_info.st_ino})
        supervisor.journal.publish(directory / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": guard_info.st_dev, "inode": guard_info.st_ino})
        supervisor.journal.publish(directory / "supervisor-status.json", {"status": "blocked", "reason": "previous blocker"})
        verify = supervisor.verify_guard_lock
        calls = []
        def verify_then_remove(parent, descriptor):
            verify(parent, descriptor)
            calls.append(True)
            if len(calls) == 2:
                guard_path.unlink()
        with patch.object(supervisor, "verify_guard_lock", side_effect=verify_then_remove):
            result = supervisor.status(self.contract)
        self.assertEqual(2, len(calls))
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["reconciliation_required"])
        self.assertIn("guard lock changed", result["reason"])

    def test_stop_reconciles_guard_removed_before_response(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        controller_path, guard_path = directory / "supervisor.lock", directory / "supervisor-guard.lock"
        controller_path.touch(mode=0o600)
        guard_path.touch(mode=0o600)
        controller_info, guard_info = controller_path.stat(), guard_path.stat()
        supervisor.journal.publish(directory / "supervisor-config.json",
                                   {"lock_device": controller_info.st_dev, "lock_inode": controller_info.st_ino,
                                    "guard_device": guard_info.st_dev, "guard_inode": guard_info.st_ino})
        supervisor.journal.publish(directory / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": guard_info.st_dev, "inode": guard_info.st_ino})
        supervisor.journal.publish(directory / "supervisor-status.json", {"status": "blocked", "reason": "previous blocker"})
        verify = supervisor.verify_guard_lock
        calls = []
        def verify_then_remove(parent, descriptor):
            verify(parent, descriptor)
            calls.append(True)
            if len(calls) == 1:
                guard_path.unlink()
        with patch.object(supervisor, "verify_guard_lock", side_effect=verify_then_remove):
            result = supervisor.stop(self.contract)
        self.assertEqual([True], calls)
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["reconciliation_required"])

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
                    result = future.result(timeout=3)
                    self.assertEqual("uncertain", result["status"])
                    self.assertEqual("observe", result["next_action"])
                    self.assertFalse((directory / "supervisor-guard.lock").exists())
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
            control_attempts = []
            def stop_at_control(fd, name, **kwargs):
                if name == "supervisor-control.lock":
                    control_attempts.append(True)
                    raise ValueError("control lock unavailable")
                return original_lock(fd, name, **kwargs)
            try:
                with patch.object(supervisor, "acquire_request_lock", side_effect=waiting_request), \
                     patch.object(supervisor, "lock_file", side_effect=stop_at_control), ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(supervisor.start, self.project, self.contract, "codex", str(self.executable))
                    self.assertTrue(entered.wait(2), "start did not request the serialization lock")
                    self.assertFalse((directory / "supervisor-control.lock").exists())
                    os.close(held)
                    held = None
                    result = future.result(timeout=3)
                    self.assertEqual("uncertain", result["status"])
                    self.assertEqual([True], control_attempts)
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

    def test_bound_resume_only_reobserves_stopped_attribution(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        (directory / "supervisor.lock").chmod(0o600)
        info = os.fstat(lock)
        config.update(schema_version=1, lock_device=info.st_dev, lock_inode=info.st_ino)
        self.bind_fixture_guard(directory, config)
        deadline = supervisor.schedule.binding(Path(self.contract), workflow.contract(self.contract),
                                               datetime.now().astimezone())
        state_hash = "c" * 64
        identifier = "auto-slice-check-attribution-" + state_hash + "-" + "d" * 64
        previous = {"status": "running", "stage": "slice-check-attribution", "repo": "api",
                    "check_stage": "gates", "phase_id": identifier, "failed_phase_id": "auto-gates-" + state_hash,
                    "deadline_at": deadline.isoformat(), "observation_only": True,
                    "observation": {"status": "running", "operation": identifier}}
        saved = {"status": "stopped", "last_result": previous}
        supervisor.journal.publish(directory / "supervisor-status.json", saved)
        supervisor.journal.publish(directory / "supervisor-stop.json", {"requested": True})
        selected, config_sha = workflow.sha(self.contract), workflow.sha(directory / "supervisor-config.json")
        runner = self.project / ".agents/workflows/ship-fix/scripts/ship_run.py"
        repositories = [{"id": name, "path": path} for name, path in self.c["repo_paths"].items()]
        policy = {"read_excludes": self.c.get("read_excludes", {}),
                  "inherited_read_policy": self.c.get("inherited_read_policy")}
        command = [sys.executable, "-I", "-B", str(runner), "resume", "--contract", self.contract,
                   "--contract-sha256", selected, "--controller-config-sha256", config_sha,
                   "--repositories", json.dumps(repositories), "--read-policy", json.dumps(policy)]
        for index, (cleanup, _, _) in enumerate(self._cleanups):
            if cleanup == self.temp.cleanup:
                del self._cleanups[index]
                break
        else:
            self.fail("Temporary fixture cleanup is missing")
        self.addCleanup(self.cleanup_controller_fixture)
        status_command = list(command)
        status_command[4] = "status"
        status = subprocess.run(status_command, cwd=self.project, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, status.returncode, status.stderr)
        self.assertEqual("observe", json.loads(status.stdout)["diagnosis"]["next_action"], status.stdout)
        self.assertIn("budget_error", json.loads(status.stdout)["diagnosis"])
        excluded_command = list(command)
        excluded_command[excluded_command.index("--read-policy") + 1] = json.dumps(
            {"read_excludes": {"api": ["private"]}, "inherited_read_policy": None})
        excluded = subprocess.run(excluded_command, cwd=self.project, capture_output=True, text=True, timeout=60)
        if excluded.returncode == 0:
            self.assertEqual("uncertain", json.loads(excluded.stdout)["status"], excluded.stdout)
        else:
            error = json.loads(excluded.stderr)
            self.assertEqual("error", error["status"])
            # Linux can reject an unsafe helper-tree traversal with ENOTDIR
            # before the policy guard emits its read_excludes diagnostic.
            self.assertTrue("read_excludes" in error["reason"] or "Not a directory" in error["reason"], error)
        self.assertTrue((directory / "supervisor-stop.json").exists())
        status_path = directory / "supervisor-status.json"
        original_status = status_path.read_bytes()
        try:
            status_path.write_text(json.dumps({**saved, "last_result": {**previous,
                "deadline_at": (deadline + timedelta(seconds=1)).isoformat()}}))
            changed = subprocess.run(command, cwd=self.project, capture_output=True, text=True, timeout=60)
            self.assertEqual(0, changed.returncode, changed.stderr)
            self.assertEqual("uncertain", json.loads(changed.stdout)["status"], changed.stdout)
            self.assertTrue((directory / "supervisor-stop.json").exists())
        finally:
            status_path.write_bytes(original_status)
        entered, release = threading.Event(), threading.Event()
        original_popen = supervisor.subprocess.Popen
        def delayed_launch(*args, **kwargs):
            entered.set()
            if not release.wait(30):
                raise TimeoutError("Stop was not observed")
            return original_popen(*args, **kwargs)
        with patch.object(supervisor.subprocess, "Popen", side_effect=delayed_launch), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(supervisor.start, self.project, self.contract, "codex", str(self.executable),
                                 expected_status=saved, expected_contract_sha256=selected, expected_config_sha256=config_sha)
            try:
                self.assertTrue(entered.wait(30), "Controller launch did not begin")
                self.assertEqual("stopping", supervisor.stop(self.contract)["status"])
            finally:
                release.set()
            cancelled = future.result(timeout=30)
        self.assertEqual("stopped", cancelled["status"], cancelled)
        self.assertEqual("cancelled", json.loads((directory / "supervisor-launch/result-1.json").read_text())["outcome"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: subprocess.run(command, cwd=self.project, capture_output=True,
                                                              text=True, timeout=90), range(2)))
        self.assertTrue(all(result.returncode == 0 for result in results), [result.stderr for result in results])
        responses = [json.loads(result.stdout) for result in results]
        self.assertTrue(any(result.get("status") == "running" for result in responses), responses)
        until = time.monotonic() + 60
        while time.monotonic() < until:
            recorded = json.loads((directory / "supervisor-status.json").read_text())
            if recorded.get("status") == "uncertain" and self.controller_locks_free():
                break
            time.sleep(.1)
        else:
            self.fail("Observation did not settle on missing original attribution evidence")
        self.assertEqual(identifier, recorded["phase_id"])
        self.assertTrue(recorded["reconciliation_required"])
        self.assertFalse(list(directory.glob("auto-slice-check-attribution-*-task.json")))
        self.assertEqual(2, len(list((directory / "supervisor-launch").glob("intent-*.json"))))
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_stopped_attribution_requires_exact_unambiguous_operation(self):
        state_hash = "c" * 64
        identifier = "auto-slice-check-attribution-" + state_hash + "-" + "d" * 64
        previous = {"status": "running", "stage": "slice-check-attribution", "repo": "api",
                    "check_stage": "gates", "phase_id": identifier, "failed_phase_id": "auto-gates-" + state_hash,
                    "deadline_at": (datetime.now().astimezone() + timedelta(hours=1)).isoformat(),
                    "observation_only": True, "observation": {"status": "running", "operation": identifier}}
        self.assertEqual(previous, supervisor.stopped_attribution_observation({"status": "stopped", "last_result": previous}))
        self.assertIsNone(supervisor.stopped_attribution_observation(
            {"status": "stopped", "reconciliation_required": True, "last_result": previous}))
        changes = ({"status": "uncertain"}, {"reconciliation_required": True}, {"observation_only": False},
                   {"failed_phase_id": "auto-gates-" + "e" * 64}, {"deadline_at": "invalid"},
                   {"observation": {"status": "running", "operation": "different"}},
                   {"unresolved_operations": [{"operation": "different"}]}, {"dispatch_observation": {"status": "running"}})
        for change in changes:
            with self.subTest(change=change):
                candidate = {"status": "stopped", "last_result": {**previous, **change}}
                self.assertIsNone(supervisor.stopped_attribution_observation(candidate))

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
                   "failed_check_budget": {"used": 1, "limit": 2, "remaining": 1},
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
        self.assertEqual(initial["failed_check_budget"], saved["failed_check_budget"])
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
        failed_budget = {"used": 1, "limit": 2, "remaining": 1}
        def dispatch_then_interrupt(*args, **kwargs):
            kwargs["attribution_dispatch"]("api", "gates", identifier, failed, deadline, failed_observation,
                                           failed_check_budget=failed_budget)
            marker = json.loads((directory / "supervisor-status.json").read_text())
            self.assertEqual(("uncertain", identifier, failed),
                             (marker["status"], marker["phase_id"], marker["failed_phase_id"]))
            self.assertTrue(marker["reconciliation_required"])
            self.assertEqual(failed_observation, marker["failed_check_observation"])
            self.assertEqual(failed_budget, marker["failed_check_budget"])
            raise KeyboardInterrupt
        with patch.object(supervisor.schedule, "step", side_effect=dispatch_then_interrupt) as step:
            with self.assertRaises(KeyboardInterrupt):
                supervisor.worker(config, lock)
            supervisor.worker(config, lock)
        step.assert_called_once()
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_author_dispatch_is_recorded_before_an_interruption(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        identifier = "auto-implement-" + "a" * 64
        deadline = datetime.now(timezone.utc) + timedelta(hours=1)
        def dispatch_then_interrupt(*args, **kwargs):
            kwargs["author_dispatch"]("api", identifier, deadline.isoformat())
            marker = json.loads((directory / "supervisor-status.json").read_text())
            self.assertEqual(("uncertain", "implementation", "api", identifier),
                             (marker["status"], marker["stage"], marker["repo"], marker["phase_id"]))
            self.assertTrue(marker["reconciliation_required"])
            raise KeyboardInterrupt
        with patch.object(supervisor.journal, "autonomous_deadline", return_value=deadline), \
             patch.object(supervisor.schedule, "step", side_effect=dispatch_then_interrupt) as step:
            with self.assertRaises(KeyboardInterrupt):
                supervisor.worker(config, lock)
            supervisor.worker(config, lock)
        step.assert_called_once()
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual(identifier, saved["phase_id"])
        self.assertEqual("observe", saved["next_action"])
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_interrupted_author_dispatch_is_reobserved_before_scheduling(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        identifier = "auto-implement-" + "a" * 64
        deadline = datetime.now(timezone.utc) + timedelta(hours=1)
        marker = {"status": "uncertain", "stage": "implementation", "repo": "api", "phase_id": identifier,
                  "deadline_at": deadline.isoformat(), "observation_only": True,
                  "observation": {"status": "unavailable", "possibly_live": True},
                  "reconciliation_required": True, "next_action": "observe",
                  "reason": "Author dispatch was interrupted; evidence requires reconciliation"}
        supervisor.journal.publish(directory / "supervisor-status.json", marker)
        outcome = {"status": "blocked", "phase_id": identifier, "reason": "Author reported a blocker"}
        with patch.object(supervisor.journal, "autonomous_deadline", return_value=deadline), \
             patch.object(supervisor.schedule.implementation, "advance", return_value=outcome) as observe, \
             patch.object(supervisor.schedule, "step", side_effect=AssertionError("unexpected dispatch")):
            supervisor.worker(config, lock)
        self.assertEqual(identifier, observe.call_args.kwargs["observe_phase_id"])
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual(("blocked", identifier), (saved["status"], saved["phase_id"]))
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_reviewer_dispatch_is_recorded_before_an_interruption(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        identifier = "auto-review-" + "a" * 64
        deadline = datetime.now(timezone.utc) + timedelta(hours=1)
        def dispatch_then_interrupt(*args, **kwargs):
            kwargs["reviewer_dispatch"]("api", identifier, deadline.isoformat())
            marker = json.loads((directory / "supervisor-status.json").read_text())
            self.assertEqual(("uncertain", "review", "api", identifier),
                             (marker["status"], marker["stage"], marker["repo"], marker["phase_id"]))
            self.assertTrue(marker["reconciliation_required"])
            raise KeyboardInterrupt
        with patch.object(supervisor.journal, "autonomous_deadline", return_value=deadline), \
             patch.object(supervisor.schedule, "step", side_effect=dispatch_then_interrupt) as step:
            with self.assertRaises(KeyboardInterrupt):
                supervisor.worker(config, lock)
            supervisor.worker(config, lock)
        step.assert_called_once()
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual(identifier, saved["phase_id"])
        self.assertEqual("observe", saved["next_action"])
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

    def test_public_start_detects_live_attribution_without_a_status_marker(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        identifier = "auto-slice-check-attribution-" + "a" * 64 + "-" + "b" * 64
        (directory / (identifier + "-task.json")).write_text("{}")
        (directory / "supervisor-config.json").unlink()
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

    def test_orphaned_attribution_scan_respects_inherited_exclusions(self):
        directory, _, _ = self.controller_recovery_fixture(2)
        value = supervisor.workflow.contract(self.contract)
        value = supervisor.workflow.with_read_policy(value, ((str(directory), ("private",)),))
        with supervisor.workflow.state.open_directory(directory) as parent, \
             patch.object(supervisor.os, "listdir", side_effect=AssertionError("Excluded directory was listed")):
            result = supervisor.orphaned_attribution_status(parent, directory, value)
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["reconciliation_required"])

    def test_orphaned_attribution_scan_deduplicates_names(self):
        directory, _, _ = self.controller_recovery_fixture(2)
        value = supervisor.workflow.contract(self.contract)
        identifier = "auto-slice-check-attribution-" + "a" * 64 + "-" + "b" * 64
        for suffix in ("-task.json", "-intent.json", "-result.json"):
            (directory / (identifier + suffix)).touch()
        (directory / "unrelated-task.json").touch()
        with supervisor.workflow.state.open_directory(directory) as parent:
            result = supervisor.orphaned_attribution_status(parent, directory, value)
        self.assertEqual([identifier], [entry["operation"] for entry in result["unresolved_operations"]])

    def test_orphaned_attribution_telemetry_remains_visible_to_status(self):
        directory, _, _ = self.controller_recovery_fixture(2)
        identifier = "auto-slice-check-attribution-" + "a" * 64 + "-" + "b" * 64
        telemetry = directory.parent / "telemetry"
        telemetry.mkdir(exist_ok=True)
        (telemetry / (identifier + "-start.json")).touch()
        (directory / "supervisor-config.json").unlink()
        (directory / "supervisor.lock").unlink()
        result = supervisor.status(self.contract)
        self.assertEqual(("uncertain", "observe"), (result["status"], result["next_action"]))
        self.assertEqual(identifier, result["unresolved_operations"][0]["operation"])
        diagnostic = supervisor.load("status_diagnosis").describe(result)
        self.assertEqual(("slice-check-attribution", identifier, "observe"),
                         (diagnostic["stage"], diagnostic["operation"], diagnostic["next_action"]))

    def test_status_observes_attribution_telemetry_when_operations_directory_is_missing(self):
        directory, _, _ = self.controller_recovery_fixture(2)
        identifier = "auto-slice-check-attribution-" + "a" * 64 + "-" + "b" * 64
        telemetry = directory.parent / "telemetry"
        telemetry.mkdir(exist_ok=True)
        (telemetry / (identifier + "-start.json")).touch()
        shutil.rmtree(directory)
        result = supervisor.status(self.contract)
        self.assertEqual(("uncertain", "observe"), (result["status"], result["next_action"]))
        self.assertEqual(identifier, result["unresolved_operations"][0]["operation"])
        with patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual(identifier, refused["unresolved_operations"][0]["operation"])

    def test_start_and_status_report_symlinked_status_as_uncertain(self):
        directory, _, _ = self.controller_recovery_fixture(2)
        (directory / "supervisor-status.json").symlink_to(directory / "missing")
        for result in (supervisor.status(self.contract),
                       supervisor.start(self.project, self.contract, "codex", str(self.executable))):
            self.assertEqual("uncertain", result["status"])
            self.assertTrue(result["reconciliation_required"])

    def test_public_start_refuses_missing_status_for_saved_controller(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        (directory / "supervisor.lock").chmod(0o600)
        info = os.fstat(lock)
        config.update(lock_device=info.st_dev, lock_inode=info.st_ino)
        (directory / "supervisor-config.json").write_text(json.dumps(config))
        self.bind_fixture_guard(directory, config)
        with patch.object(supervisor.journal, "inspect_current", side_effect=AssertionError("Unbound operation opened")) as inspect, \
             patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        inspect.assert_not_called()
        launch.assert_not_called()
        self.assertEqual(("uncertain", "observe"), (refused["status"], refused["next_action"]))
        self.assertTrue(refused["reconciliation_required"])
        self.assertTrue(refused["observation"]["possibly_live"])
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))
        observed = supervisor.status(self.contract)
        self.assertEqual(("uncertain", "observe"), (observed["status"], observed["next_action"]))
        diagnosis = supervisor.load("status_diagnosis").attach(observed)["diagnosis"]
        self.assertEqual("observe", diagnosis["next_action"])

    def test_public_start_refuses_unreadable_or_invalid_status(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        (directory / "supervisor.lock").chmod(0o600)
        info = os.fstat(lock)
        config.update(lock_device=info.st_dev, lock_inode=info.st_ino)
        (directory / "supervisor-config.json").write_text(json.dumps(config))
        self.bind_fixture_guard(directory, config)
        for payload in (b"{invalid", b"\xff\xfe", b"{}", b"[]", b'{"status":[]}', b'{"status":"bogus"}',
                        b'{"status":"running","reconciliation_required":"true"}',
                        b'{"status":"stopped","last_result":{"status":"running","observation_only":"true"}}',
                        b'{"status":"stopped","last_result":"unknown"}',
                        b'{"status":"running","stage":42}',
                        b'{"status":"blocked","phase_id":"gate-1","reason":[]}',
                        b'{"status":"blocked","observation":{"status":"finished","possibly_live":"true"}}',
                        b'{"status":"running","unresolved_operations":"unknown"}'):
            with self.subTest(payload=payload):
                (directory / "supervisor-status.json").write_bytes(payload)
                with patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
                    refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
                launch.assert_not_called()
                self.assertEqual(("uncertain", "observe"), (refused["status"], refused["next_action"]))
                self.assertTrue(refused["reconciliation_required"])
                self.assertTrue(refused["observation"]["possibly_live"])
                try:
                    recorded = json.loads(payload)
                except (ValueError, UnicodeError):
                    pass
                else:
                    self.assertEqual(recorded, refused["recorded_status_evidence"])
                observed = supervisor.status(self.contract)
                self.assertEqual(("uncertain", "observe"), (observed["status"], observed["next_action"]))
                self.assertEqual("observe", supervisor.load("status_diagnosis").attach(observed)["diagnosis"]["next_action"])
                self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_concurrent_starts_do_not_restart_saved_controller_without_status(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        (directory / "supervisor.lock").chmod(0o600)
        info = os.fstat(lock)
        config.update(lock_device=info.st_dev, lock_inode=info.st_ino)
        (directory / "supervisor-config.json").write_text(json.dumps(config))
        barrier = threading.Barrier(2)
        def start():
            barrier.wait(timeout=3)
            return supervisor.start(self.project, self.contract, "codex", str(self.executable))
        with patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch, \
             ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(start) for _ in range(2)]
            results = [future.result(timeout=10) for future in futures]
        launch.assert_not_called()
        for result in results:
            self.assertEqual(("uncertain", "observe"), (result["status"], result["next_action"]))
            self.assertTrue(result["reconciliation_required"])
            self.assertTrue(result["observation"]["possibly_live"])
        self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_attribution_without_observation_marker_cannot_restart(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        (directory / "supervisor.lock").chmod(0o600)
        info = os.fstat(lock)
        config.update(lock_device=info.st_dev, lock_inode=info.st_ino)
        (directory / "supervisor-config.json").write_text(json.dumps(config))
        self.bind_fixture_guard(directory, config)
        previous = {"status": "running", "stage": "slice-check-attribution", "phase_id": "attribution"}
        supervisor.journal.publish(directory / "supervisor-status.json", previous)
        with patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual("observe", refused["next_action"])
        self.assertTrue(refused["reconciliation_required"])
        observed = supervisor.status(self.contract)
        self.assertTrue(observed["reconciliation_required"])
        self.assertEqual("observe", supervisor.load("status_diagnosis").attach(observed)["diagnosis"]["next_action"])

    def test_blocked_attribution_observation_without_reconciliation_flag_cannot_restart(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        (directory / "supervisor.lock").chmod(0o600)
        info = os.fstat(lock)
        config.update(lock_device=info.st_dev, lock_inode=info.st_ino)
        (directory / "supervisor-config.json").write_text(json.dumps(config))
        previous = {"status": "blocked", "stage": "slice-check-attribution", "phase_id": "attribution",
                    "observation_only": True}
        supervisor.journal.publish(directory / "supervisor-status.json", previous)
        with patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertTrue(refused["reconciliation_required"])
        self.assertEqual("observe", refused["next_action"])

    def test_saved_run_with_live_worker_observation_cannot_restart(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        (directory / "supervisor.lock").chmod(0o600)
        info = os.fstat(lock)
        config.update(lock_device=info.st_dev, lock_inode=info.st_ino)
        (directory / "supervisor-config.json").write_text(json.dumps(config))
        self.bind_fixture_guard(directory, config)
        for status, operation_status in (("running", "running"), ("blocked", "running"), ("stopped", "running"),
                                         ("completed", "running"), ("blocked", "unverified"), ("uncertain", "bogus"),
                                         ("blocked", "finished")):
            with self.subTest(status=status, operation_status=operation_status):
                previous = {"status": status, "stage": "gates", "repo": "api", "phase_id": "gate-1",
                            "reason": "Check requires attention", "observation": {"status": operation_status}}
                (directory / "supervisor-status.json").write_text(json.dumps(previous))
                with patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
                    refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
                launch.assert_not_called()
                self.assertEqual(previous, refused["last_result"])
                self.assertEqual(("uncertain", "observe"), (refused["status"], refused["next_action"]))
                observed = supervisor.status(self.contract)
                self.assertEqual(previous, observed["last_result"])
                self.assertEqual("observe", supervisor.load("status_diagnosis").attach(observed)["diagnosis"]["next_action"])
                self.assertFalse(list((directory / "controller-recovery").rglob("attempt-*.json")))

    def test_interrupted_operation_without_observation_cannot_restart(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        (directory / "supervisor.lock").chmod(0o600)
        info = os.fstat(lock)
        config.update(lock_device=info.st_dev, lock_inode=info.st_ino)
        (directory / "supervisor-config.json").write_text(json.dumps(config))
        self.bind_fixture_guard(directory, config)
        previous = {"status": "running", "stage": "gates", "repo": "api", "phase_id": "gate-1"}
        supervisor.journal.publish(directory / "supervisor-status.json", previous)
        with patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual(previous, refused["last_result"])
        self.assertEqual(("uncertain", "observe"), (refused["status"], refused["next_action"]))
        observed = supervisor.status(self.contract)
        self.assertEqual("observe", supervisor.load("status_diagnosis").attach(observed)["diagnosis"]["next_action"])

    def test_nested_reconciliation_and_observation_only_prevent_restart(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        (directory / "supervisor.lock").touch(mode=0o600)
        for previous in ({"status": "blocked", "observation_only": True},
                         {"status": "blocked", "last_result": {"status": "blocked", "reconciliation_required": True}}):
            with self.subTest(previous=previous):
                (directory / "supervisor-status.json").write_text(json.dumps(previous))
                with patch.object(supervisor.subprocess, "Popen") as launch:
                    result = supervisor.start(self.project, self.contract, "codex", str(self.executable))
                launch.assert_not_called()
                self.assertEqual("uncertain", result["status"])
                self.assertEqual("observe", result["next_action"])
                self.assertEqual(previous, result["last_result"])

    def test_previous_worker_observation_is_not_discarded(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        (directory / "supervisor.lock").chmod(0o600)
        info = os.fstat(lock)
        config.update(lock_device=info.st_dev, lock_inode=info.st_ino)
        (directory / "supervisor-config.json").write_text(json.dumps(config))
        previous = {"status": "blocked", "stage": "gates", "phase_id": "gate-1",
                    "observation": {"status": "finished"}, "previous_observation": {"status": "running"}}
        supervisor.journal.publish(directory / "supervisor-status.json", previous)
        with patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual(previous, refused["last_result"])
        self.assertEqual("observe", refused["next_action"])

    def test_legacy_scenario_without_intent_requires_reconciliation(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        (directory / "supervisor.lock").chmod(0o600)
        info = os.fstat(lock)
        config.update(lock_device=info.st_dev, lock_inode=info.st_ino)
        (directory / "supervisor-config.json").write_text(json.dumps(config))
        previous = {"status": "blocked", "stage": "scenario-before", "phase_id": "scenario-1",
                    "reason": "Scenario worker did not publish an intent; reconciliation is required"}
        supervisor.journal.publish(directory / "supervisor-status.json", previous)
        with patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual(previous, refused["last_result"])
        self.assertEqual("observe", refused["next_action"])

    def test_completed_scenario_observation_retains_original_status(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        (directory / "supervisor.lock").chmod(0o600)
        info = os.fstat(lock)
        config.update(lock_device=info.st_dev, lock_inode=info.st_ino)
        (directory / "supervisor-config.json").write_text(json.dumps(config))
        self.bind_fixture_guard(directory, config)
        previous = {"status": "blocked", "stage": "scenario-before", "repo": "api", "phase_id": "scenario-1",
                    "reason": "Symptom was not reproduced", "observation": "not-reproduced",
                    "scenario_observation": "not-reproduced"}
        supervisor.journal.publish(directory / "supervisor-status.json", previous)
        observed = supervisor.status(self.contract)
        self.assertEqual(previous, observed["last_result"])
        self.assertEqual(("uncertain", "observe"), (observed["status"], observed["next_action"]))

    def test_missing_controller_lock_preserves_saved_status_without_restart(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        previous = {"status": "running", "stage": "gates", "phase_id": "gate-1",
                    "observation": {"status": "running"}}
        supervisor.journal.publish(directory / "supervisor-status.json", previous)
        observed = supervisor.status(self.contract)
        self.assertEqual(previous, observed["last_result"])
        self.assertEqual(("uncertain", "observe"), (observed["status"], observed["next_action"]))
        with patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual(previous, refused["last_result"])
        self.assertFalse((directory / "supervisor.lock").exists())

    def test_controller_lock_removed_before_open_is_not_recreated(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        previous = {"status": "running", "stage": "gates", "phase_id": "gate-1",
                    "observation": {"status": "running"}}
        supervisor.journal.publish(directory / "supervisor-status.json", previous)
        lock_path = directory / "supervisor.lock"
        lock_path.touch(mode=0o600)
        original_lock_file = supervisor.lock_file
        def remove_before_open(fd, name, **kwargs):
            if name == "supervisor.lock":
                lock_path.unlink()
            return original_lock_file(fd, name, **kwargs)
        with patch.object(supervisor, "lock_file", side_effect=remove_before_open), \
             patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual(previous, refused["last_result"])
        self.assertEqual(("uncertain", "observe"), (refused["status"], refused["next_action"]))
        self.assertFalse(lock_path.exists())

    def test_controller_lock_removed_after_open_preserves_status(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        previous = {"status": "running", "stage": "gates", "phase_id": "gate-1",
                    "observation": {"status": "running"}}
        supervisor.journal.publish(directory / "supervisor-status.json", previous)
        lock_path = directory / "supervisor.lock"
        original_lock_file = supervisor.lock_file
        def remove_after_open(fd, name, **kwargs):
            descriptor = original_lock_file(fd, name, **kwargs)
            if name == "supervisor.lock":
                lock_path.unlink()
            return descriptor
        lock_path.touch(mode=0o600)
        with patch.object(supervisor, "lock_file", side_effect=remove_after_open), \
             patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual(previous, refused["last_result"])
        self.assertEqual("observe", refused["next_action"])
        self.assertFalse(lock_path.exists())
        lock_path.touch(mode=0o600)
        original_verify = supervisor.verify_controller_lock
        def remove_before_verify(fd, descriptor):
            lock_path.unlink()
            return original_verify(fd, descriptor)
        with patch.object(supervisor, "verify_controller_lock", side_effect=remove_before_verify):
            observed = supervisor.status(self.contract)
        self.assertEqual(previous, observed["last_result"])
        self.assertEqual(("uncertain", "observe"), (observed["status"], observed["next_action"]))
        self.assertFalse(lock_path.exists())

    def test_controller_lock_replaced_after_open_preserves_status_and_closes_fd(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        previous = {"status": "running", "stage": "gates", "phase_id": "gate-1",
                    "observation": {"status": "running"}}
        supervisor.journal.publish(directory / "supervisor-status.json", previous)
        lock_path = directory / "supervisor.lock"
        saved_path = directory / "supervisor-original.lock"
        lock_path.touch(mode=0o600)
        original_lock_file = supervisor.lock_file
        opened = []
        def replace_after_open(fd, name, **kwargs):
            descriptor = original_lock_file(fd, name, **kwargs)
            if name == "supervisor.lock":
                opened.append(descriptor)
                lock_path.rename(saved_path)
                lock_path.touch(mode=0o600)
            return descriptor
        with patch.object(supervisor, "lock_file", side_effect=replace_after_open), \
             patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual(previous, refused["last_result"])
        self.assertEqual("observe", refused["next_action"])
        self.assertEqual(1, len(opened))
        with self.assertRaises(OSError):
            os.fstat(opened[0])

    def test_controller_lock_replaced_during_open_is_uncertain(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        previous = {"status": "running", "stage": "gates", "phase_id": "gate-1",
                    "observation": {"status": "running"}}
        supervisor.journal.publish(directory / "supervisor-status.json", previous)
        lock_path = directory / "supervisor.lock"
        lock_path.touch(mode=0o600)
        target = lock_path.stat()
        original_fstat = os.fstat
        replaced = []
        def replace_before_fstat(fd):
            info = original_fstat(fd)
            if os.path.samestat(info, target) and not replaced:
                replaced.append(True)
                lock_path.unlink()
                lock_path.touch(mode=0o600)
                return original_fstat(fd)
            return info
        with patch.object(supervisor.os, "fstat", side_effect=replace_before_fstat), \
             patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertTrue(replaced)
        self.assertEqual(previous, refused["last_result"])
        self.assertEqual(("uncertain", "observe"), (refused["status"], refused["next_action"]))

    def test_controller_lock_removed_immediately_before_launch_blocks_spawn(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        lock_path = directory / "supervisor.lock"
        original_lock_file = supervisor.lock_file
        def remove_before_launch(fd, name, **kwargs):
            descriptor = original_lock_file(fd, name, **kwargs)
            if name == "supervisor-stderr":
                lock_path.unlink()
            return descriptor
        with patch.object(supervisor.schedule.review, "ensure_models"), \
             patch.object(supervisor, "lock_file", side_effect=remove_before_launch), \
             patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual(("uncertain", "observe"), (refused["status"], refused["next_action"]))
        self.assertFalse(lock_path.exists())

    def test_guard_lock_removed_immediately_before_launch_blocks_spawn(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        guard_path = directory / "supervisor-guard.lock"
        original_lock_file = supervisor.lock_file
        removed = []
        def remove_before_launch(fd, name, **kwargs):
            descriptor = original_lock_file(fd, name, **kwargs)
            if name == "supervisor-stderr":
                guard_path.unlink()
                removed.append(True)
            return descriptor
        with patch.object(supervisor.schedule.review, "ensure_models"), \
             patch.object(supervisor, "lock_file", side_effect=remove_before_launch), \
             patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual([True], removed)
        self.assertEqual(("uncertain", "observe"), (result["status"], result["next_action"]))
        self.assertFalse(guard_path.exists())

    def test_guard_anchor_loss_preserves_already_observed_status(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        recorded = {"status": "blocked", "stage": "preflight", "repo": "api", "reason": "check failed"}
        supervisor.journal.publish(directory / "supervisor-status.json", recorded)
        (directory / "supervisor.lock").touch(mode=0o600)
        guard_path = directory / "supervisor-guard.lock"
        guard_path.touch(mode=0o600)
        info = guard_path.stat()
        supervisor.journal.publish(directory / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": info.st_dev, "inode": info.st_ino})
        original_lock_file = supervisor.lock_file
        opened = []
        def remove_after_anchor_open(parent, name, **kwargs):
            descriptor = original_lock_file(parent, name, **kwargs)
            if name == "supervisor-guard.lock":
                opened.append(True)
                if len(opened) == 2:
                    guard_path.unlink()
                    (directory / "supervisor-status.json").unlink()
            return descriptor
        with patch.object(supervisor, "lock_file", side_effect=remove_after_anchor_open), \
             patch.object(supervisor.subprocess, "Popen") as launch:
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual(2, len(opened))
        self.assertEqual("uncertain", result["status"])
        self.assertEqual(recorded, result["last_result"])

    def test_status_and_lock_removed_before_launch_keep_observed_status(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        recorded = {"status": "blocked", "stage": "preflight", "repo": "api", "reason": "check failed"}
        supervisor.journal.publish(directory / "supervisor-status.json", recorded)
        lock_path = directory / "supervisor.lock"
        lock_path.touch(mode=0o600)
        guard_path = directory / "supervisor-guard.lock"
        guard_path.touch(mode=0o600)
        guard_info = guard_path.stat()
        supervisor.journal.publish(directory / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": guard_info.st_dev, "inode": guard_info.st_ino})
        original_lock_file = supervisor.lock_file
        removed = []
        def remove_before_launch(fd, name, **kwargs):
            descriptor = original_lock_file(fd, name, **kwargs)
            if name == "supervisor-stderr":
                lock_path.unlink()
                (directory / "supervisor-status.json").unlink()
                removed.append(True)
            return descriptor
        with patch.object(supervisor.schedule.review, "ensure_models"), \
             patch.object(supervisor, "lock_file", side_effect=remove_before_launch), \
             patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual([True], removed)
        self.assertEqual(recorded, result["last_result"])
        self.assertEqual(("uncertain", "observe"), (result["status"], result["next_action"]))

    def test_status_changed_immediately_before_launch_blocks_spawn(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        saved = {"status": "blocked", "stage": "preflight", "repo": "api", "reason": "previous blocker"}
        current = {"status": "running", "stage": "gates", "phase_id": "gate-1",
                   "observation": {"status": "running"}}
        supervisor.journal.publish(directory / "supervisor-status.json", saved)
        (directory / "supervisor.lock").touch(mode=0o600)
        guard_path = directory / "supervisor-guard.lock"
        guard_path.touch(mode=0o600)
        info = guard_path.stat()
        supervisor.journal.publish(directory / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": info.st_dev, "inode": info.st_ino})
        original_lock_file = supervisor.lock_file
        changed = []
        def replace_before_launch(parent, name, **kwargs):
            descriptor = original_lock_file(parent, name, **kwargs)
            if name == "supervisor-stderr":
                replacement = directory / "status-replacement.json"
                replacement.write_text(json.dumps(current))
                os.replace(replacement, directory / "supervisor-status.json")
                changed.append(True)
            return descriptor
        with patch.object(supervisor.schedule.review, "ensure_models"), \
             patch.object(supervisor, "lock_file", side_effect=replace_before_launch), \
             patch.object(supervisor.subprocess, "Popen") as launch:
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual([True], changed)
        self.assertEqual("uncertain", result["status"])
        self.assertEqual(saved, result["last_result"])
        self.assertEqual(current, result["current_status_evidence"])
        self.assert_controller_lock_available(directory)

    def test_new_null_status_before_first_launch_requires_reconciliation(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        status_path = directory / "supervisor-status.json"
        original_lock_file = supervisor.lock_file
        inserted = []
        def insert_before_launch(parent, name, **kwargs):
            descriptor = original_lock_file(parent, name, **kwargs)
            if name == "supervisor-stderr":
                status_path.write_text("null")
                inserted.append(True)
            return descriptor
        with patch.object(supervisor.schedule.review, "ensure_models"), \
             patch.object(supervisor, "lock_file", side_effect=insert_before_launch), \
             patch.object(supervisor.subprocess, "Popen") as launch:
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual([True], inserted)
        self.assertEqual("uncertain", result["status"])
        self.assertIn("current_status_evidence", result)
        self.assertIsNone(result["current_status_evidence"])
        self.assertTrue(result["current_status_exists"])
        self.assertTrue((directory / "supervisor-config.json").exists())
        status_path.unlink()
        with patch.object(supervisor.subprocess, "Popen") as launch:
            repeated = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual("uncertain", repeated["status"])
        self.assertTrue(repeated["reconciliation_required"])
        status_path.write_text(json.dumps({"status": "blocked", "reason": "replacement"}))
        with patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unreconciled retry")) as launch:
            replaced = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        self.assertEqual("uncertain", replaced["status"])
        self.assertTrue(replaced["reconciliation_required"])

    def test_controller_lock_removed_during_launch_reports_uncertainty(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        lock_path = directory / "supervisor.lock"
        process = Mock(pid=4321)
        process.stdin = Mock()
        def launch_then_remove(*args, **kwargs):
            lock_path.unlink()
            return process
        with patch.object(supervisor.schedule.review, "ensure_models"), \
             patch.object(supervisor.subprocess, "Popen", side_effect=launch_then_remove):
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual(("uncertain", "observe", 4321), (result["status"], result["next_action"], result["pid"]))
        self.assertFalse(lock_path.exists())

    def test_guard_lock_removed_during_launch_reports_uncertainty(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        guard_path = directory / "supervisor-guard.lock"
        process = Mock(pid=4321)
        process.stdin = Mock()
        def launch_then_remove(*args, **kwargs):
            guard_path.unlink()
            return process
        with patch.object(supervisor.schedule.review, "ensure_models"), \
             patch.object(supervisor.subprocess, "Popen", side_effect=launch_then_remove):
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual(("uncertain", "observe", 4321), (result["status"], result["next_action"], result["pid"]))
        self.assertFalse(guard_path.exists())

    def test_real_controller_cannot_start_work_after_lock_removed_during_launch(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        lock_path = directory / "supervisor.lock"
        original_popen = subprocess.Popen
        children = []
        def launch_then_remove(*args, **kwargs):
            process = original_popen(*args, **kwargs)
            children.append(process)
            self.addCleanup(self.cleanup_controller_child, process)
            lock_path.unlink()
            return process
        with patch.object(supervisor.schedule.review, "ensure_models"), \
             patch.object(supervisor.subprocess, "Popen", side_effect=launch_then_remove):
            result = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual(("uncertain", "observe"), (result["status"], result["next_action"]))
        self.assertEqual(1, len(children))
        children[0].wait(timeout=30)
        self.assertFalse(list(directory.glob("*-intent.json")))
        self.assertFalse(lock_path.exists())

    def test_lost_launch_response_keeps_live_child_controller_lock(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        previous = {"status": "blocked", "stage": "preflight", "repo": "api", "reason": "check failed"}
        supervisor.journal.publish(directory / "supervisor-status.json", previous)
        (directory / "supervisor.lock").touch(mode=0o600)
        guard_path = directory / "supervisor-guard.lock"
        guard_path.touch(mode=0o600)
        guard_info = guard_path.stat()
        supervisor.journal.publish(directory / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": guard_info.st_dev, "inode": guard_info.st_ino})
        original_popen = subprocess.Popen
        children = []
        def launch_then_raise(*args, **kwargs):
            process = original_popen(*args, **kwargs)
            children.append(process)
            self.addCleanup(self.cleanup_controller_child, process)
            raise OSError("Parent could not confirm launch")
        try:
            with patch.object(supervisor.schedule.review, "ensure_models"), \
                 patch.object(supervisor.subprocess, "Popen", side_effect=launch_then_raise) as launch:
                with self.assertRaisesRegex(OSError, "could not confirm"):
                    supervisor.start(self.project, self.contract, "codex", str(self.executable))
                self.assertEqual("running", supervisor.status(self.contract)["status"])
                with self.assertRaisesRegex(ValueError, "already running"):
                    supervisor.start(self.project, self.contract, "codex", str(self.executable))
            self.assertEqual(1, launch.call_count)
            self.assertEqual(1, len(children))
            self.assertFalse(list(directory.glob("*-intent.json")))
        finally:
            for child in children:
                child.stdin.close()
                try:
                    child.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
                    raise

    def test_unconfirmed_launch_after_child_exit_requires_budgeted_reconciliation(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        (directory / "supervisor-control.lock").touch(mode=0o600)
        previous = {"status": "blocked", "stage": "preflight", "repo": "api", "reason": "check failed"}
        supervisor.journal.publish(directory / "supervisor-status.json", previous)
        (directory / "supervisor.lock").touch(mode=0o600)
        guard_path = directory / "supervisor-guard.lock"
        guard_path.touch(mode=0o600)
        guard_info = guard_path.stat()
        supervisor.journal.publish(directory / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": guard_info.st_dev, "inode": guard_info.st_ino})
        original_popen = subprocess.Popen
        children = []
        def launch_then_raise(*args, **kwargs):
            process = original_popen(*args, **kwargs)
            children.append(process)
            self.addCleanup(self.cleanup_controller_child, process)
            raise OSError("Parent could not confirm launch")
        try:
            with patch.object(supervisor.schedule.review, "ensure_models"), \
                 patch.object(supervisor.subprocess, "Popen", side_effect=launch_then_raise):
                with self.assertRaisesRegex(OSError, "could not confirm"):
                    supervisor.start(self.project, self.contract, "codex", str(self.executable))
            self.assertEqual(1, len(children))
            children[0].stdin.close()
            children[0].wait(timeout=30)
            observed = supervisor.status(self.contract)
            self.assertEqual("uncertain", observed["status"], observed)
            self.assertEqual(previous, observed["last_result"])
            self.assertIn("unconfirmed", observed["launch_observation"]["reason"])
            stop = directory / "supervisor-stop.json"
            supervisor.journal.publish(stop, {"requested_at": "2026-01-01T00:00:00+00:00"})
            attempts = set((directory / "controller-recovery").rglob("attempt-*.json"))
            with patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unaccounted controller retry")) as launch:
                result = supervisor.start(self.project, self.contract, "codex", str(self.executable))
            launch.assert_not_called()
            self.assertTrue(result["reconciliation_required"])
            self.assertEqual("observe", result["next_action"])
            self.assertTrue(stop.exists())
            self.assertEqual(attempts, set((directory / "controller-recovery").rglob("attempt-*.json")))
        finally:
            for child in children:
                if child.poll() is None:
                    child.stdin.close()
                    try:
                        child.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()

    @staticmethod
    def cleanup_controller_child(child):
        if child.stdin is not None and not child.stdin.closed:
            child.stdin.close()
        if child.poll() is None:
            child.kill()
        child.wait(timeout=30)

    def test_status_rechecks_controller_lock_before_returning(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        previous = {"status": "blocked", "stage": "preflight", "repo": "api", "reason": "check failed"}
        supervisor.journal.publish(directory / "supervisor-status.json", previous)
        lock_path = directory / "supervisor.lock"
        lock_path.touch(mode=0o600)
        info = lock_path.stat()
        control_path = directory / "supervisor-control.lock"
        control_path.touch(mode=0o600)
        control_info = control_path.stat()
        self.bind_fixture_guard(directory, {"lock_device": info.st_dev, "lock_inode": info.st_ino,
                                            "control_device": control_info.st_dev, "control_inode": control_info.st_ino})
        actual_control_observation = supervisor.control_in_progress
        def remove_during_status(parent):
            busy = actual_control_observation(parent)
            lock_path.unlink()
            (directory / "supervisor-status.json").unlink()
            return busy
        with patch.object(supervisor, "control_in_progress", side_effect=remove_during_status) as observe_control:
            observed = supervisor.status(self.contract)
        observe_control.assert_called_once()
        self.assertEqual(previous, observed["last_result"])
        self.assertEqual(("uncertain", "observe"), (observed["status"], observed["next_action"]))
        self.assertFalse(lock_path.exists())

    def test_symlinked_controller_status_requires_observation(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        (directory / "supervisor.lock").chmod(0o600)
        info = os.fstat(lock)
        config.update(lock_device=info.st_dev, lock_inode=info.st_ino)
        (directory / "supervisor-config.json").write_text(json.dumps(config))
        self.bind_fixture_guard(directory, config)
        target = self.root / "untrusted-status.json"
        target.write_text('{"status":"completed"}')
        (directory / "supervisor-status.json").symlink_to(target)
        with patch.object(supervisor.subprocess, "Popen", side_effect=AssertionError("Unexpected controller restart")) as launch:
            refused = supervisor.start(self.project, self.contract, "codex", str(self.executable))
        launch.assert_not_called()
        with patch.object(supervisor.journal, "exists_at", wraps=supervisor.journal.exists_at) as exists:
            observed = supervisor.status(self.contract)
        self.assertIn("supervisor-status.json", [call.args[1] for call in exists.call_args_list])
        for result in (refused, observed):
            self.assertEqual(("uncertain", "observe"), (result["status"], result["next_action"]))
            self.assertTrue(result["reconciliation_required"])
            self.assertTrue(result["observation"]["possibly_live"])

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
