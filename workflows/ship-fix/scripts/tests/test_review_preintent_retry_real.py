"""A reviewer worker can recover a confirmed pre-intent failure."""

import hashlib
import fcntl
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_agent_review import AgentReviewTests, autonomous_review, workflow


class ReviewPreintentRetryTests(AgentReviewTests):
    def test_bound_controller_recovers_exhausted_reviewer_on_same_run(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
            "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
            "gate_fix_limit": 3, "technical_retries": 0, "recovery_retries": 1, "deadline_seconds": 86400}
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True}
        self.save("contract.json", self.c)
        self.save("run.json", {"schema_version": 2, "run_id": self.c["run_id"], "workflow": self.c["workflow"],
                               "repos": self.c["repos"], "description": "Reviewer recovery fixture",
                               "started_at": datetime.now(timezone.utc).isoformat()})
        self.ready()
        self.implement()
        selected = workflow.sha(self.contract)
        binding = workflow.state.controller_binding.scope(self.contract, (), selected)
        binding.__enter__()
        self.addCleanup(binding.__exit__, None, None, None)
        supervisor = autonomous_review.load("autonomous_supervisor")
        original_deadline = supervisor.schedule.binding(Path(self.contract), self.c, datetime.now(timezone.utc))
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        with patch.object(autonomous_review.phase.agent_operation, "start", return_value=None):
            first = autonomous_review.advance(*args)
        identifier, operations = first["phase_id"], self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        binding_record = autonomous_review.journal.worker_binding_record(identifier, workflow.state.controller_binding.current())
        autonomous_review.journal.publish(operations / (identifier + "-worker-binding.json"), binding_record,
                                          policy_contract=self.contract)
        launch["worker_binding_sha256"] = autonomous_review.journal.worker_binding_record_hash(binding_record)
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("review worker failed before intent")
        until, result = time.monotonic() + 120, first
        while result["status"] in {"running", "uncertain"} and time.monotonic() < until:
            result = autonomous_review.advance(*args)
            time.sleep(.02)
        self.assertEqual("blocked", result["status"], result)
        self.executable.chmod(0o644)
        self.addCleanup(lambda: self.executable.chmod(0o755) if self.executable.exists() else None)
        while time.monotonic() < until:
            result = autonomous_review.advance(*args)
            if result.get("dependency_observation", {}).get("status") == "unavailable":
                break
            time.sleep(.02)
        self.assertEqual("unavailable", result.get("dependency_observation", {}).get("status"), result)
        for name in ("supervisor.lock", "supervisor-control.lock", "supervisor-request.lock", "supervisor-guard.lock"):
            (operations / name).touch(mode=0o600)
        controller, control, guard = ((operations / name).stat() for name in
            ("supervisor.lock", "supervisor-control.lock", "supervisor-guard.lock"))
        config = {"schema_version": 1, "project_root": str(self.project), "contract_path": self.contract,
                  "contract_sha256": selected, "host": "codex", "executable": str(self.executable),
                  "lock_device": controller.st_dev, "lock_inode": controller.st_ino,
                  "control_device": control.st_dev, "control_inode": control.st_ino,
                  "guard_device": guard.st_dev, "guard_inode": guard.st_ino}
        supervisor.journal.publish(operations / "supervisor-config.json", config)
        supervisor.journal.publish(operations / "supervisor-guard-binding.json",
                                   {"schema_version": 1, "device": guard.st_dev, "inode": guard.st_ino})
        saved = {**result, "repo": "api", "stage": "review", "deadline_at": original_deadline.isoformat()}
        supervisor.journal.publish(operations / "supervisor-status.json", saved)
        source = Path(__file__).resolve().parents[4]
        shutil.copytree(source / "roles", self.project / ".agents/roles")
        shutil.copytree(source / "platforms", self.project / ".agents/platforms")
        shutil.copy(source / "install/templates/agent-models.yaml", self.project / ".agents/agent-models.yaml")
        (self.project / ".codex/agents/reviewer.toml").unlink()
        synced = subprocess.run([sys.executable, "-I", "-B", supervisor.schedule.review.MODELS, "sync", "--host", "codex"],
                                cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, synced.returncode, synced.stderr)
        runner = self.project / ".agents/workflows/ship-fix/scripts/ship_run.py"
        repositories = [{"id": name, "path": path} for name, path in self.c["repo_paths"].items()]
        common = ["--contract", self.contract, "--contract-sha256", selected, "--controller-config-sha256",
                  workflow.sha(operations / "supervisor-config.json"), "--repositories", json.dumps(repositories),
                  "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None})]
        def invoke(action, extra=()):
            command = [sys.executable, "-I", "-B", str(runner), action, *common, *extra]
            completed = subprocess.run(command, cwd=self.project, capture_output=True, text=True, timeout=90)
            self.assertEqual(0, completed.returncode, completed.stderr)
            return json.loads(completed.stdout)
        for index, (cleanup, _, _) in enumerate(self._cleanups):
            if cleanup == self.temp.cleanup:
                del self._cleanups[index]
                break
        else:
            self.fail("Temporary fixture cleanup is missing")
        def cleanup_run():
            supervisor.stop(self.contract)
            until = time.monotonic() + 60
            while time.monotonic() < until:
                descriptors = []
                try:
                    for name in ("supervisor.lock", "supervisor-guard.lock"):
                        descriptor = os.open(operations / name, os.O_RDWR | os.O_NOFOLLOW)
                        descriptors.append(descriptor)
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.temp.cleanup()
                    return
                except OSError:
                    time.sleep(.1)
                finally:
                    for descriptor in descriptors:
                        os.close(descriptor)
            self.temp._finalizer.detach()
            self.fail("Controller did not stop; fixture retained at " + str(self.root))
        self.addCleanup(cleanup_run)
        status = invoke("status")
        self.assertEqual("recover", status["diagnosis"]["next_action"], status)
        entered, release = threading.Event(), threading.Event()
        original_verify = supervisor.verify_bound_reviewer_recovery
        def delayed_verification(*args, **kwargs):
            entered.set()
            if not release.wait(30):
                raise TimeoutError("Stop was not observed")
            return original_verify(*args, **kwargs)
        with patch.object(supervisor, "verify_bound_reviewer_recovery", side_effect=delayed_verification), \
             ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(supervisor.bound_dependency_recovery, self.project, self.contract, result["blocker"],
                                 "Restored reviewer executable", inherited_policy=(), expected_contract_sha256=selected,
                                 expected_config_sha256=workflow.sha(operations / "supervisor-config.json"))
            try:
                self.assertTrue(entered.wait(30), "Recovery did not begin verification")
                self.assertEqual("stopping", supervisor.stop(self.contract)["status"])
            finally:
                release.set()
            stopped = future.result(timeout=30)
        self.assertEqual("uncertain", stopped["status"], stopped)
        self.assertTrue((operations / "supervisor-stop.json").exists())
        self.assertFalse(list(operations.glob("same-run-recovery-*-request.json")))
        (operations / "supervisor-stop.json").unlink()
        self.executable.chmod(0o755)
        extra = ("--blocker", result["blocker"], "--reason", "Restored reviewer executable")
        status_path = operations / "supervisor-status.json"
        original_status = status_path.read_bytes()
        try:
            status_path.write_text(json.dumps({**saved, "recovery_retries_used": 1, "recovery_retries_limit": 1}))
            refused = invoke("recover", extra)
            self.assertEqual("uncertain", refused["status"], refused)
            self.assertFalse(list(operations.glob("same-run-recovery-*-request.json")))
        finally:
            status_path.write_bytes(original_status)
        with ThreadPoolExecutor(max_workers=2) as pool:
            concurrent = list(pool.map(lambda _: invoke("recover", extra), range(2)))
        self.assertTrue(all(item.get("status") in {"running", "uncertain", "recorded"} for item in concurrent), concurrent)
        recovered = next((item for item in concurrent if item.get("status") == "recorded"), concurrent[0])
        while recovered["status"] in {"running", "uncertain"} and time.monotonic() < until:
            time.sleep(.1)
            recovered = invoke("recover", extra)
        self.assertEqual("recorded", recovered["status"], recovered)
        self.assertEqual(1, len(list(operations.glob("same-run-recovery-*-request.json"))))
        status = invoke("status")
        self.assertEqual("resume", status["diagnosis"]["next_action"], status)
        original_status = status_path.read_bytes()
        try:
            status_path.write_text(json.dumps({**saved, "recovery_retries_used": 0, "recovery_retries_limit": 0}))
            blocked = invoke("resume")
            self.assertEqual("uncertain", blocked["status"], blocked)
            self.assertFalse(list((operations / "supervisor-launch").glob("intent-*.json")))
        finally:
            status_path.write_bytes(original_status)
        history_before = [(path, path.read_bytes()) for _, path, _ in workflow.history(self.run / "api")]
        with ThreadPoolExecutor(max_workers=2) as pool:
            resumed = list(pool.map(lambda _: invoke("resume"), range(2)))
        self.assertTrue(any(item.get("status") == "running" for item in resumed), resumed)
        try:
            while time.monotonic() < until:
                rows = workflow.history(self.run / "api")
                if any(row[2].get("status") == "reviewed" for row in rows):
                    break
                time.sleep(.1)
            else:
                self.fail("Controller did not complete the original review")
            self.assertEqual(1, len(list(operations.glob(identifier + "-retry-*-task.json"))))
            self.assertTrue(all(path.read_bytes() == content for path, content in history_before))
            self.assertEqual(original_deadline, autonomous_review.journal.autonomous_deadline(self.contract))
            self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        finally:
            supervisor.stop(self.contract)
    def test_recovered_review_phase_locks_repository_before_boundary(self):
        order = []
        deadline = datetime(2099, 1, 1, tzinfo=timezone.utc)
        read_fd, write_fd = os.pipe()
        os.close(write_fd)
        @contextmanager
        def boundary(contract, *, deadline=None):
            self.assertLessEqual(deadline, expected_deadline)
            order.append("boundary")
            yield
        expected_deadline = deadline
        def acquire(locks, *, deadline):
            self.assertLessEqual(datetime.fromisoformat(deadline), expected_deadline)
            order.append("repository")
            return [read_fd]
        journal = SimpleNamespace(autonomous_deadline=lambda _: deadline, acquire_repository_locks=acquire)
        handoffs = SimpleNamespace(consumer_locks=lambda *args, **kwargs: [{"path": "/tmp/test-lock", "mode": "exclusive"}])
        access = SimpleNamespace(contract=lambda _: {"repos": ["api"], "autonomy": {"technical_retries": 0}},
                                 guarded_sha=lambda *_: "unchanged")
        artifacts = SimpleNamespace(guard_path=lambda *_: None, read_policy=lambda _: ())
        recorder = workflow.phase_events.PhaseRecorder(workflow.state, artifacts, None, 1, {}, access, journal, handoffs, boundary)
        record = {"event": "phase-start", "phase": "review", "repo": "api", "previous_state_sha256": "a" * 64,
                  "phase_id": "auto-review-" + "a" * 64 + "-retry-1", "review_source_policy": "bound"}
        with self.assertRaisesRegex(ValueError, "requires a bound source"):
            recorder.phase_from_record("/tmp/run/contract.json", {**record, "review_source_policy": None}, "/tmp/out")
        def verify_phase(*args, **kwargs):
            self.assertEqual(deadline, kwargs["recovery_deadline"])
            order.append("phase")
        with patch.object(recorder, "_phase_from_record", side_effect=verify_phase):
            recorder.phase_from_record("/tmp/run/contract.json", record, "/tmp/out")
        self.assertEqual(["repository", "boundary", "phase"], order)

    def test_retry_classifier_is_guarded_before_import(self):
        with patch.object(autonomous_review.phase.agent_operation.runtime_access, "guard",
                          side_effect=ValueError("read_excludes")), patch.object(autonomous_review, "load") as load:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                autonomous_review.technical_failure({"status": "process-failed"}, {"status": "failed"},
                                                    contract=self.contract)
        load.assert_not_called()

    def test_corrected_reviewer_host_continues_same_run_and_seals_recovery(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 0, "recovery_retries": 1, "deadline_seconds": 86400}
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True}
        self.save("contract.json", self.c)
        self.save("run.json", {"schema_version": 2, "run_id": self.c["run_id"], "workflow": self.c["workflow"],
                               "repos": self.c["repos"], "description": "Reviewer recovery fixture",
                               "started_at": datetime.now(timezone.utc).isoformat()})
        self.ready()
        self.implement()
        policy = ((str(self.repo.resolve()), ("protected-fixture",)),)
        selected = workflow.sha(self.contract)
        binding = workflow.state.controller_binding.scope(self.contract, policy, selected)
        binding.__enter__()
        self.addCleanup(binding.__exit__, None, None, None)
        (self.run / "operations").mkdir(exist_ok=True)
        original_deadline = autonomous_review.load("autonomous_schedule").binding(
            Path(self.contract), self.c, datetime.now(timezone.utc))
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        with patch.object(autonomous_review.phase.agent_operation, "start", return_value=None):
            first = autonomous_review.advance(*args)
        identifier = first["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        current = workflow.state.controller_binding.current()
        binding_record = autonomous_review.journal.worker_binding_record(identifier, current)
        autonomous_review.journal.publish(operations / (identifier + "-worker-binding.json"), binding_record,
                                          policy_contract=self.contract)
        launch["worker_binding_sha256"] = autonomous_review.journal.worker_binding_record_hash(binding_record)
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("review worker failed before intent")
        deadline = time.monotonic() + 120
        result = first
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            time.sleep(.02)
        self.assertEqual("blocked", result["status"], result)
        self.executable.chmod(0o644)
        self.addCleanup(self.executable.chmod, 0o755)
        result = {"status": "running"}
        while time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            if (result["status"] not in {"running", "uncertain"} and
                    not (result.get("diagnostic", {}).get("status") == "unverified"
                         and "waiting for repository lock" in result["diagnostic"].get("reason", ""))):
                break
            time.sleep(.02)
        self.assertEqual("unavailable", result.get("dependency_observation", {}).get("status"), result)
        runtime = autonomous_review.phase.agent_operation.runtime_access
        original_guard = runtime.guard
        def guarded_probe(contract, paths):
            if any(Path(path).name == "recovery_probe.py" for path in paths):
                raise ValueError("read_excludes")
            return original_guard(contract, paths)
        with patch.object(runtime, "guard", side_effect=guarded_probe), patch.object(
                autonomous_review, "load", wraps=autonomous_review.load) as loaded:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                autonomous_review.advance(*args)
            self.assertNotIn("recovery_probe", [call.args[0] for call in loaded.call_args_list])
        blocker = result["blocker"]
        diagnosis = autonomous_review.load("status_diagnosis")
        status = diagnosis.attach_budget({**result, "repo": "api", "stage": "review"}, self.contract, workflow,
                                         autonomous_review.journal, autonomous_review.phase.agent_operation.runtime_access)
        self.assertEqual("recover", status["diagnosis"]["next_action"], status)
        self.assertEqual(result["diagnostic"]["retirement_evidence"]["path"],
                         status["diagnosis"]["evidence"]["verified_retirement"]["path"])
        ledger_lock = operations / "same-run-recovery.lock"
        original_lock_mode = ledger_lock.stat().st_mode & 0o777
        original_run_mode = self.run.stat().st_mode & 0o777
        original_operations_mode = operations.stat().st_mode & 0o777
        try:
            ledger_lock.chmod(0o400)
            operations.chmod(0o555)
            self.run.chmod(0o555)
            readonly = diagnosis.attach_budget({**result, "repo": "api", "stage": "review"}, self.contract, workflow,
                                               autonomous_review.journal, runtime)
            self.assertEqual("recover", readonly["diagnosis"]["next_action"], readonly)
        finally:
            self.run.chmod(original_run_mode)
            operations.chmod(original_operations_mode)
            ledger_lock.chmod(original_lock_mode)
        moved_lock = operations / "saved-recovery.lock"
        ledger_lock.rename(moved_lock)
        try:
            missing = diagnosis.attach_budget({**result, "repo": "api", "stage": "review"}, self.contract, workflow,
                                              autonomous_review.journal, runtime)
            self.assertEqual("observe", missing["diagnosis"]["next_action"], missing)
            self.assertFalse(ledger_lock.exists())
            os.mkfifo(ledger_lock)
            try:
                malformed = diagnosis.attach_budget({**result, "repo": "api", "stage": "review"}, self.contract,
                                                    workflow, autonomous_review.journal, runtime)
                self.assertEqual("observe", malformed["diagnosis"]["next_action"], malformed)
                self.assertIn("serialization lock", malformed["diagnosis"]["budget_error"])
                ledger = autonomous_review.load("recovery_ledger")
                unresolved = ledger.recover(self.contract, blocker, "Restored reviewer host executable")
                self.assertEqual("uncertain", unresolved["status"], unresolved)
                self.assertTrue(unresolved["reconciliation_required"], unresolved)
            finally:
                ledger_lock.unlink()
            before_intents = sorted(path.name for path in operations.glob("*-intent.json"))
            revisited = autonomous_review.advance(*args)
            self.assertEqual("uncertain", revisited["status"], revisited)
            self.assertTrue(revisited["reconciliation_required"], revisited)
            self.assertEqual(before_intents, sorted(path.name for path in operations.glob("*-intent.json")))
            self.assertFalse(ledger_lock.exists())
        finally:
            if ledger_lock.exists():
                ledger_lock.unlink()
            moved_lock.rename(ledger_lock)
        restored = diagnosis.attach_budget({**result, "repo": "api", "stage": "review"}, self.contract,
                                           workflow, autonomous_review.journal, runtime)
        self.assertEqual("recover", restored["diagnosis"]["next_action"], restored)
        runner_path = Path(autonomous_review.__file__).parent.parent / "scripts" / "ship_run.py"
        runner_spec = importlib.util.spec_from_file_location("test_reviewer_status_runner", runner_path)
        runner = importlib.util.module_from_spec(runner_spec)
        runner_spec.loader.exec_module(runner)
        bootstrap = autonomous_review.load("autonomous_bootstrap")
        bootstrap_result = {**result, "repo": "api", "stage": "review", "contract_path": self.contract,
                            "controller_contract_sha256": selected}
        auto_args = ["auto-status", "--bootstrap-dir", str(self.project), "--repositories",
                     json.dumps([{"id": "api", "path": str(self.repo)}]), "--read-policy",
                     json.dumps({"read_excludes": {"api": ["protected-fixture"]}, "inherited_read_policy": None})]
        token = workflow.state.controller_binding._current.set(None)
        try:
            with patch.object(runner, "bootstrap_module", return_value=bootstrap), \
                    patch.object(bootstrap, "status", return_value=bootstrap_result):
                auto_status = runner.main(auto_args)
        finally:
            workflow.state.controller_binding._current.reset(token)
        self.assertEqual("recover", auto_status["diagnosis"]["next_action"], auto_status)
        with patch.object(workflow.state.controller_binding, "current", return_value=None):
            unbound = diagnosis.attach_budget({**result, "repo": "api", "stage": "review"}, self.contract, workflow,
                                              autonomous_review.journal, runtime)
        self.assertEqual("inspect-evidence", unbound["diagnosis"]["next_action"])
        with (operations / (identifier + ".lock")).open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            running = diagnosis.attach_budget({**result, "repo": "api", "stage": "review"}, self.contract, workflow,
                                              autonomous_review.journal, runtime)
        self.assertEqual("observe", running["diagnosis"]["next_action"])
        probe_task = json.loads((operations / (blocker + "-recovery-probe-task.json")).read_text())
        repo_lock = Path(probe_task["locks"][0]["path"])
        moved_repo_lock = repo_lock.with_name(repo_lock.name + ".test-saved")
        repo_lock.rename(moved_repo_lock)
        try:
            missing_repo = diagnosis.attach_budget({**result, "repo": "api", "stage": "review"}, self.contract,
                                                   workflow, autonomous_review.journal, runtime)
            self.assertEqual("inspect-evidence", missing_repo["diagnosis"]["next_action"], missing_repo)
            self.assertFalse(repo_lock.exists())
        finally:
            moved_repo_lock.rename(repo_lock)
        with Path(probe_task["locks"][0]["path"]).open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            locked = diagnosis.attach_budget({**result, "repo": "api", "stage": "review"}, self.contract, workflow,
                                             autonomous_review.journal, runtime)
        self.assertEqual("observe", locked["diagnosis"]["next_action"], locked)
        with ledger_lock.open("r") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            concurrent = diagnosis.attach_budget({**result, "repo": "api", "stage": "review"}, self.contract, workflow,
                                                 autonomous_review.journal, runtime)
        self.assertEqual("observe", concurrent["diagnosis"]["next_action"], concurrent)
        class AfterDeadline(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(timezone.utc) + timedelta(days=2)
        with patch.object(diagnosis, "datetime", AfterDeadline), patch.object(
                autonomous_review.journal, "autonomous_deadline",
                return_value=AfterDeadline.fromtimestamp(original_deadline.timestamp(), timezone.utc)), patch.object(
                diagnosis, "acquire_status_repository_locks", side_effect=AssertionError("lock was attempted")):
            expired = diagnosis.attach_budget({**result, "repo": "api", "stage": "review"}, self.contract, workflow,
                                              autonomous_review.journal, runtime)
        self.assertTrue(expired["diagnosis"]["deadline_expired"])
        self.assertEqual("inspect-evidence", expired["diagnosis"]["next_action"], expired)
        class DuringWait(datetime):
            calls = 0
            @classmethod
            def now(cls, tz=None):
                cls.calls += 1
                return datetime.now(timezone.utc) + (timedelta(days=2) if cls.calls > 1 else timedelta())
        with patch.object(diagnosis, "datetime", DuringWait), patch.object(
                autonomous_review.journal, "autonomous_deadline",
                return_value=DuringWait.fromtimestamp(original_deadline.timestamp(), timezone.utc)), patch.object(
                diagnosis, "acquire_status_repository_locks", side_effect=TimeoutError("lock wait expired")):
            expired_wait = diagnosis.attach_budget({**result, "repo": "api", "stage": "review"}, self.contract,
                                                   workflow, autonomous_review.journal, runtime)
        self.assertTrue(expired_wait["diagnosis"]["deadline_expired"])
        self.assertEqual("inspect-evidence", expired_wait["diagnosis"]["next_action"], expired_wait)
        self.assertIn("lock wait expired", expired_wait["diagnosis"]["retirement_verification_error"])
        retired = Path(result["diagnostic"]["retirement_evidence"]["path"])
        original_retired = retired.read_bytes()
        acquire = diagnosis.acquire_status_repository_locks
        def change_during_lock(*args, **kwargs):
            with ledger_lock.open("r") as competing:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(competing, fcntl.LOCK_EX | fcntl.LOCK_NB)
            descriptors = acquire(*args, **kwargs)
            retired.write_bytes(original_retired + b" ")
            return descriptors
        try:
            with patch.object(diagnosis, "acquire_status_repository_locks", side_effect=change_during_lock):
                raced = diagnosis.attach_budget({**result, "repo": "api", "stage": "review"}, self.contract,
                                                workflow, autonomous_review.journal, runtime)
            self.assertEqual("inspect-evidence", raced["diagnosis"]["next_action"], raced)
        finally:
            retired.write_bytes(original_retired)
        try:
            retired.write_bytes(original_retired + b" ")
            changed = diagnosis.attach_budget({**result, "repo": "api", "stage": "review"}, self.contract, workflow,
                                              autonomous_review.journal, runtime)
            self.assertEqual("inspect-evidence", changed["diagnosis"]["next_action"])
        finally:
            retired.write_bytes(original_retired)
        self.assertEqual("scheduler-binding", status["diagnosis"]["deadline_source"])
        self.assertEqual(original_deadline.isoformat(), status["diagnosis"]["original_deadline_at"])
        self.assertEqual({"used": 0, "limit": 1, "remaining": 1}, status["diagnosis"]["budgets"]["recovery_retries"])
        self.executable.chmod(0o755)
        ledger = autonomous_review.load("recovery_ledger")
        recovered = {"status": "running"}
        while recovered["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            recovered = ledger.recover(self.contract, blocker, "Restored reviewer host executable")
            time.sleep(.02)
        self.assertEqual("recorded", recovered["status"], recovered)
        after = recovered["observation"]["operation"]
        different_policy = ((str(self.repo.resolve()), ("another-protection",)),)
        with workflow.state.controller_binding.scope(self.contract, different_policy, selected):
            value = workflow.contract(self.contract)
            ledger.observation(Path(self.contract), value, after, "available", workflow=workflow,
                               journal=autonomous_review.journal, runtime=runtime)
            with self.assertRaisesRegex(ValueError, "binding reconciliation"):
                ledger.observation(Path(self.contract), value, after, "available", workflow=workflow,
                                   journal=autonomous_review.journal, runtime=runtime, verify_binding=True)
        after_binding = operations / (after + "-worker-binding.json")
        after_launch = operations / (after + "-worker-request.json")
        original_after_binding = after_binding.read_bytes()
        original_after_launch = after_launch.read_bytes()
        try:
            different = {**workflow.state.controller_binding.current(),
                         "inherited_policy": ((str(self.repo.resolve()), ("different-protection",)),)}
            different_record = autonomous_review.journal.worker_binding_record(after, different)
            after_binding.write_text(json.dumps(different_record, sort_keys=True, ensure_ascii=True) + "\n")
            different_launch = json.loads(original_after_launch)
            different_launch["worker_binding_sha256"] = autonomous_review.journal.worker_binding_record_hash(different_record)
            after_launch.write_text(json.dumps(different_launch, sort_keys=True, ensure_ascii=True) + "\n")
            invalid = diagnosis.attach_budget({**result, "repo": "api", "stage": "review"}, self.contract, workflow,
                                              autonomous_review.journal, runtime)
            self.assertEqual("inspect-evidence", invalid["diagnosis"]["next_action"], invalid)
        finally:
            after_binding.write_bytes(original_after_binding)
            after_launch.write_bytes(original_after_launch)
        value = workflow.contract(self.contract)
        module = Path(autonomous_review.__file__).with_name("reviewer_recovery_probe.py")
        inherited = workflow.with_read_policy(value, ((str(module.parent), (module.name,)),))
        with patch("importlib.util.spec_from_file_location", wraps=importlib.util.spec_from_file_location) as loaded:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                autonomous_review.load("author_recovery_proof").successful(
                    self.contract, inherited, "api", identifier.removeprefix("auto-review-"), identifier, live=False, guard_path=workflow.guard_path)
            self.assertNotIn(str(module), [str(call.args[1]) for call in loaded.call_args_list if len(call.args) > 1])
        role = operations / (identifier + "-role.json")
        inherited_role = workflow.with_read_policy(value, ((str(role.parent), (role.name,)),))
        with patch.object(autonomous_review.journal, "read", wraps=autonomous_review.journal.read) as reads:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                autonomous_review.load("author_recovery_proof").successful(
                    self.contract, inherited_role, "api", identifier.removeprefix("auto-review-"), identifier, live=False, guard_path=workflow.guard_path)
            self.assertNotIn(str(role), [str(call.args[0]) for call in reads.call_args_list if call.args])
        status = diagnosis.attach_budget({**result, "repo": "api", "stage": "review"}, self.contract, workflow,
                                         autonomous_review.journal, autonomous_review.phase.agent_operation.runtime_access)
        self.assertEqual("resume", status["diagnosis"]["next_action"], status)
        self.assertEqual(original_deadline.isoformat(), status["diagnosis"]["original_deadline_at"])
        state_hash = identifier.removeprefix("auto-review-")
        reviewer_proof = autonomous_review.load("reviewer_recovery_proof")
        for name in ("agent_operation.py", "recovery_ledger.py", "repo_handoffs.py"):
            dependency = Path(autonomous_review.__file__).with_name(name)
            inherited_dependency = workflow.with_read_policy(value, ((str(dependency.parent), (name,)),))
            with patch("importlib.util.spec_from_file_location", wraps=importlib.util.spec_from_file_location) as loaded:
                with self.assertRaisesRegex(ValueError, "read_excludes"):
                    reviewer_proof.require_chain(self.contract, inherited_dependency, "api", state_hash,
                        identifier + "-retry-1", autonomous_review.journal.now(), timestamp=workflow.timestamp,
                        require=workflow.require, guard_path=workflow.guard_path)
                self.assertNotIn(str(dependency), [str(call.args[1]) for call in loaded.call_args_list if len(call.args) > 1])
        previous = workflow.history(self.run / "api")[-1][2]
        runtime = autonomous_review.phase.agent_operation.runtime_access
        original_guard = runtime.guard
        def guarded(contract, paths):
            if any(Path(path).name == "author_recovery_proof.py" for path in paths):
                raise ValueError("read_excludes")
            return original_guard(contract, paths)
        with patch.object(runtime, "guard", side_effect=guarded), patch.object(
                autonomous_review, "load", wraps=autonomous_review.load) as loaded:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                autonomous_review.select_attempt(self.project, Path(self.contract), value, "api", state_hash, previous)
            self.assertNotIn("author_recovery_proof", [call.args[0] for call in loaded.call_args_list])
        locks = workflow.repo_handoffs.consumer_locks(value, "api", workflow=workflow, journal=autonomous_review.journal)
        descriptors = autonomous_review.journal.acquire_repository_locks(locks)
        worker_lock = os.open(operations / (identifier + ".lock"), os.O_RDWR)
        try:
            fcntl.flock(worker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            proof = autonomous_review.load("reviewer_recovery_proof")
            with self.assertRaises(BlockingIOError):
                proof.require_chain(self.contract, value, "api", state_hash, identifier + "-retry-1",
                                    autonomous_review.journal.now(), timestamp=workflow.timestamp, require=workflow.require,
                                    guard_path=workflow.guard_path, live=True)
        finally:
            os.close(worker_lock)
            for descriptor in descriptors:
                os.close(descriptor)
        worker_lock = os.open(operations / (identifier + ".lock"), os.O_RDWR)
        try:
            fcntl.flock(worker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, "worker lock is busy"):
                autonomous_review.phase.start(self.project, self.contract, identifier + "-retry-1", "review", "api",
                                               "codex", str(self.executable), "RESULT_MODE=return Review the source")
            self.assertFalse((self.run / "telemetry" / (identifier + "-retry-1-start.json")).exists())
        finally:
            os.close(worker_lock)
        retry_id = identifier + "-retry-1"
        retry_start = self.run / "telemetry" / (retry_id + "-start.json")
        anchor, _ = autonomous_review.phase.review_anchor(Path(self.contract), "api", None)
        phase_record = {**anchor, "review_source_policy": "bound", "phase_id": retry_id,
                        "phase": "review", "event": "phase-start", "repo": "api",
                        "at": datetime.now(timezone.utc).isoformat()}
        expired_at_link = []

        class ExpiredAtLink(datetime):
            @classmethod
            def now(cls, tz=None):
                return original_deadline + timedelta(seconds=1)

        clock = patch.object(workflow.phase_events, "datetime", ExpiredAtLink)
        def expire_before_link():
            expired_at_link.append(True)
            clock.start()
        try:
            with self.assertRaisesRegex(ValueError, "Autonomous deadline expired"):
                workflow.phase_from_record(self.contract, phase_record, str(retry_start), before_link=expire_before_link)
        finally:
            clock.stop()
        self.assertEqual([True], expired_at_link)
        self.assertFalse(retry_start.exists())
        result = {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            time.sleep(.02)
        self.assertEqual("reviewed", result["status"], result)
        self.assertTrue(result["phase_id"].endswith("-retry-1"))
        retry_task = json.loads((operations / (result["phase_id"] + "-task.json")).read_text())
        self.assertEqual(locks, retry_task["locks"])
        retry_phase = json.loads(Path(retry_task["phase_start_path"]).read_text())
        excluded_state = Path(retry_phase["previous_state_path"])
        inherited_state = workflow.with_read_policy(value, ((str(excluded_state.parent), (excluded_state.name,)),))
        agent = autonomous_review.phase.agent_operation
        with patch.object(agent.operation_journal, "read", wraps=agent.operation_journal.read) as reads:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                agent.verify_repair_source(retry_task, inherited_value=inherited_state)
            self.assertNotIn(str(excluded_state), [str(call.args[0]) for call in reads.call_args_list if call.args])
        proof_path = Path(autonomous_review.__file__).with_name("reviewer_recovery_proof.py")
        inherited_proof = workflow.with_read_policy(value, ((str(proof_path.parent), (proof_path.name,)),))
        with patch.object(autonomous_review.phase.agent_operation, "load",
                          wraps=autonomous_review.phase.agent_operation.load) as loaded:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                autonomous_review.phase.agent_operation.verify_repair_source(retry_task, inherited_value=inherited_proof)
            self.assertNotIn("reviewer_recovery_proof", [call.args[0] for call in loaded.call_args_list])
        descriptors = autonomous_review.journal.acquire_repository_locks(retry_task["locks"])
        contender = os.open(locks[0]["path"], os.O_RDWR)
        try:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(contender)
            for descriptor in descriptors:
                os.close(descriptor)
        event = workflow.history(self.run / "api")[-1][2]
        self.assertIn(recovered["recovery_path"], event["artifact_hashes"])
        self.assertIn(recovered["result_path"], event["artifact_hashes"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        result_path = Path(recovered["result_path"])
        original = result_path.read_bytes()
        try:
            result_path.write_text(json.dumps({"status": "available"}))
            with self.assertRaises(ValueError):
                workflow.validate_history(self.contract, "api")
        finally:
            result_path.write_bytes(original)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_reviewer_retry_beyond_technical_limit_requires_recovery_before_dispatch(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 0, "recovery_retries": 1, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        previous = workflow.history(self.run / "api")[-1][1]
        identifier = "auto-review-" + workflow.sha(previous) + "-retry-1"
        with self.assertRaisesRegex(ValueError, "Review host recovery is missing"):
            autonomous_review.phase.start(self.project, self.contract, identifier, "review", "api", "codex",
                                           str(self.executable), "RESULT_MODE=return Review the source")
        self.assertFalse((self.run / "operations" / (identifier + "-intent.json")).exists())
        self.assertFalse((self.run / "operations" / (identifier + "-task.json")).exists())

    def test_completed_reviewer_failure_then_host_recovery_preserves_both_attempts(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "recovery_retries": 1, "deadline_seconds": 86400}
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text("not json")
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        actual_start = autonomous_review.phase.agent_operation.start
        def intercept(*args, **kwargs):
            return None if "-retry-1" in args[1] else actual_start(*args, **kwargs)
        deadline = time.monotonic() + 180
        with patch.object(autonomous_review.phase.agent_operation, "start", side_effect=intercept):
            while time.monotonic() < deadline:
                result = autonomous_review.advance(*args)
                if "-retry-1" in result.get("phase_id", ""):
                    break
                self.assertEqual("running", result["status"], result)
                time.sleep(.02)
            else:
                self.fail("Reviewer retry did not start")
        identifier = result["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("review retry failed before intent")
        result = {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            time.sleep(.02)
        self.assertEqual("blocked", result["status"], result)
        self.executable.chmod(0o644)
        self.addCleanup(self.executable.chmod, 0o755)
        while time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            if (result["status"] not in {"running", "uncertain"} and
                    not (result.get("diagnostic", {}).get("status") == "unverified"
                         and "waiting for repository lock" in result["diagnostic"].get("reason", ""))):
                break
            time.sleep(.02)
        self.assertEqual("unavailable", result.get("dependency_observation", {}).get("status"), result)
        self.executable.chmod(0o755)
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        ledger = autonomous_review.load("recovery_ledger")
        recovered = {"status": "running"}
        while recovered["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            recovered = ledger.recover(self.contract, result["blocker"], "Restored reviewer host executable")
            time.sleep(.02)
        self.assertEqual("recorded", recovered["status"], recovered)
        result = {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            time.sleep(.02)
        self.assertEqual("reviewed", result["status"], result)
        self.assertTrue(result["phase_id"].endswith("-retry-2"))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_recovered_reviewer_rechecks_every_earlier_retired_worker(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "recovery_retries": 1, "deadline_seconds": 86400}
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        operations = self.run / "operations"
        def fail_before_intent(identifier):
            task = json.loads((operations / (identifier + "-task.json")).read_text())
            launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                      "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                      "policy_contract": task["contract_path"]}
            (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (operations / (identifier + "-worker-stderr")).write_text("review worker failed before intent")
        with patch.object(autonomous_review.phase.agent_operation, "start", return_value=None):
            first = autonomous_review.advance(*args)
        original = first["phase_id"]
        fail_before_intent(original)
        deadline = time.monotonic() + 180
        with patch.object(autonomous_review.phase.agent_operation, "start", return_value=None):
            while time.monotonic() < deadline:
                result = autonomous_review.advance(*args)
                if result.get("phase_id") == original + "-retry-1":
                    break
                self.assertEqual("running", result["status"], result)
                time.sleep(.02)
            else:
                self.fail("Reviewer retry did not start")
        failed = result["phase_id"]
        fail_before_intent(failed)
        result = {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            time.sleep(.02)
        self.assertEqual("blocked", result["status"], result)
        self.executable.chmod(0o644)
        self.addCleanup(self.executable.chmod, 0o755)
        while time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            if (result["status"] not in {"running", "uncertain"} and
                    not (result.get("diagnostic", {}).get("status") == "unverified"
                         and "waiting for repository lock" in result["diagnostic"].get("reason", ""))):
                break
            time.sleep(.02)
        self.assertEqual("unavailable", result.get("dependency_observation", {}).get("status"), result)
        self.executable.chmod(0o755)
        ledger = autonomous_review.load("recovery_ledger")
        recovered = {"status": "running"}
        while recovered["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            recovered = ledger.recover(self.contract, result["blocker"], "Restored reviewer host executable")
            time.sleep(.02)
        self.assertEqual("recorded", recovered["status"], recovered)
        value = workflow.contract(self.contract)
        locks = workflow.repo_handoffs.consumer_locks(value, "api", workflow=workflow, journal=autonomous_review.journal)
        descriptors = autonomous_review.journal.acquire_repository_locks(locks)
        first_lock = os.open(operations / (original + ".lock"), os.O_RDWR)
        try:
            fcntl.flock(first_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            proof = autonomous_review.load("reviewer_recovery_proof")
            with self.assertRaises(BlockingIOError):
                proof.require_chain(self.contract, value, "api", original.removeprefix("auto-review-"),
                                    original + "-retry-2", autonomous_review.journal.now(), timestamp=workflow.timestamp,
                                    require=workflow.require, guard_path=workflow.guard_path, live=True)
        finally:
            os.close(first_lock)
            for descriptor in descriptors:
                os.close(descriptor)
        result = {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            time.sleep(.02)
        self.assertEqual("reviewed", result["status"], result)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        first_lock = os.open(operations / (original + ".lock"), os.O_RDWR)
        try:
            fcntl.flock(first_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        finally:
            os.close(first_lock)

    def test_exhausted_reviewer_reports_original_host_condition_without_retry(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 0, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        with patch.object(autonomous_review.phase.agent_operation, "start", return_value=None):
            first = autonomous_review.advance(*args)
        self.assertEqual("running", first["status"], first)
        identifier = first["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("review worker failed before intent")
        deadline = time.monotonic() + 120
        result = first
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            time.sleep(.02)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("pre-intent", result["failure"])
        self.executable.chmod(0o644)
        self.addCleanup(self.executable.chmod, 0o755)
        observed = autonomous_review.advance(*args)
        self.assertEqual("not-executable", observed["diagnostic"]["condition"], observed)
        self.assertEqual(str(self.executable), observed["diagnostic"]["executable"])
        evidence = observed["diagnostic"]["retirement_evidence"]
        self.assertEqual(identifier, json.loads(Path(evidence["path"]).read_text())["phase_id"])
        self.assertEqual((0, 0), (observed["technical_retries_used"], observed["technical_retries_limit"]))
        self.assertFalse(list(operations.glob(identifier + "-retry-*-task.json")))
        value = workflow.contract(self.contract)
        locks = workflow.repo_handoffs.consumer_locks(value, "api", workflow=workflow, journal=autonomous_review.journal)
        descriptors = autonomous_review.journal.acquire_repository_locks(locks)
        try:
            started = time.monotonic()
            busy = autonomous_review.advance(*args)
            self.assertLess(time.monotonic() - started, 5)
            self.assertEqual("unverified", busy["diagnostic"]["status"], busy)
        finally:
            for descriptor in descriptors:
                os.close(descriptor)
        self.source.write_text("unrelated change\n")
        changed = autonomous_review.advance(*args)
        self.assertEqual("unverified", changed["diagnostic"]["status"], changed)

    def test_reviewer_retry_is_sealed_and_rejects_diagnostic_tampering(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 2, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        with patch.object(autonomous_review.phase.agent_operation, "start", return_value=None):
            first = autonomous_review.advance(*args)
        self.assertEqual("running", first["status"], first)
        identifier = first["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        diagnostic = operations / (identifier + "-worker-stderr")
        diagnostic.write_text("review worker failed before intent")
        deadline, result = time.monotonic() + 120, first
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            time.sleep(.02)
        self.assertEqual("reviewed", result["status"], result)
        self.assertTrue(result["phase_id"].endswith("-retry-1"), result)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        with self.assertRaisesRegex(ValueError, "already been retired"):
            autonomous_review.journal.start_worker(operations, identifier, task["argv"], self.project, task["prompt"],
                                                   locks=task["locks"], policy_contract=self.contract)
        diagnostic.write_text("tampered")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([ReviewPreintentRetryTests("test_bound_controller_recovers_exhausted_reviewer_on_same_run"),
                               ReviewPreintentRetryTests("test_reviewer_retry_is_sealed_and_rejects_diagnostic_tampering"),
                               ReviewPreintentRetryTests("test_recovered_review_phase_locks_repository_before_boundary"),
                               ReviewPreintentRetryTests("test_retry_classifier_is_guarded_before_import"),
                               ReviewPreintentRetryTests("test_exhausted_reviewer_reports_original_host_condition_without_retry"),
                               ReviewPreintentRetryTests("test_corrected_reviewer_host_continues_same_run_and_seals_recovery"),
                               ReviewPreintentRetryTests("test_reviewer_retry_beyond_technical_limit_requires_recovery_before_dispatch"),
                               ReviewPreintentRetryTests("test_completed_reviewer_failure_then_host_recovery_preserves_both_attempts"),
                               ReviewPreintentRetryTests("test_recovered_reviewer_rechecks_every_earlier_retired_worker")])
