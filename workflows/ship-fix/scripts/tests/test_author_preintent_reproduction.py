"""Reproduce the initial-author worker failure before recorded intent."""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import fcntl
import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

from test_autonomous_implementation import AutonomousImplementationTests, author_script, implementation, workflow


class AuthorPreintentReproductionTests(AutonomousImplementationTests):
    def test_bound_controller_recovers_exhausted_author_on_same_run(self):
        self.c["autonomy"].update(technical_retries=0, recovery_retries=1, scope_reconciliation_retries=1)
        self.c["telemetry_policy"]["agent_review_required"] = True
        self.save("contract.json", self.c)
        self.save("run.json", {"schema_version": 2, "run_id": self.run.name, "workflow": "fix", "repos": ["api"],
                               "started_at": datetime.now(timezone.utc).isoformat(), "description": "Author recovery fixture"})
        selected = workflow.sha(self.contract)
        binding = workflow.state.controller_binding.scope(self.contract, (), selected)
        binding.__enter__()
        self.addCleanup(binding.__exit__, None, None, None)
        supervisor = implementation.load("autonomous_supervisor")
        (self.run / "operations").mkdir(exist_ok=True)
        original_deadline = supervisor.schedule.binding(Path(self.contract), self.c, datetime.now(timezone.utc))
        identifier, _ = self.prepare_failed_launch()
        operations = self.run / "operations"
        binding_record = implementation.journal.worker_binding_record(identifier, workflow.state.controller_binding.current())
        implementation.journal.publish(operations / (identifier + "-worker-binding.json"), binding_record,
                                       policy_contract=self.contract)
        launch_path = operations / (identifier + "-worker-request.json")
        launch = json.loads(launch_path.read_text())
        launch["worker_binding_sha256"] = implementation.journal.worker_binding_record_hash(binding_record)
        launch_path.write_text(json.dumps(launch))
        self.assertEqual("blocked", self.finish()["status"])
        self.executable.chmod(0o644)
        self.addCleanup(lambda: self.executable.chmod(0o755) if self.executable.exists() else None)
        until, saved = time.monotonic() + 120, None
        while time.monotonic() < until:
            saved = self.wait_for_unavailable_dependency()
            if saved.get("dependency_observation", {}).get("status") == "unavailable":
                break
            time.sleep(.05)
        self.assertEqual("unavailable", saved.get("dependency_observation", {}).get("status"), saved)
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
        supervisor.journal.publish(operations / "supervisor-status.json",
                                   {**saved, "repo": "api", "stage": "implementation", "deadline_at": original_deadline.isoformat()})
        source = Path(__file__).resolve().parents[4]
        shutil.copytree(source / "roles", self.project / ".agents/roles")
        shutil.copytree(source / "platforms", self.project / ".agents/platforms")
        shutil.copy(source / "install/templates/agent-models.yaml", self.project / ".agents/agent-models.yaml")
        (self.project / ".codex/agents/implementer.toml").unlink()
        synced = subprocess.run([sys.executable, "-I", "-B", supervisor.schedule.review.MODELS, "sync", "--host", "codex"],
                                cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, synced.returncode, synced.stderr)
        runner = self.project / ".agents/workflows/ship-fix/scripts/ship_run.py"
        repositories = [{"id": name, "path": path} for name, path in self.c["repo_paths"].items()]
        common = ["--contract", self.contract, "--contract-sha256", selected, "--controller-config-sha256",
                  workflow.sha(operations / "supervisor-config.json"), "--repositories", json.dumps(repositories),
                  "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None})]
        def invoke(action, extra=()):
            completed = subprocess.run([sys.executable, "-I", "-B", str(runner), action, *common, *extra],
                                       cwd=self.project, capture_output=True, text=True, timeout=90)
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
        self.executable.chmod(0o755)
        extra = ("--blocker", saved["blocker"], "--reason", "Restored author executable")
        status_path = operations / "supervisor-status.json"
        original_status = status_path.read_bytes()
        try:
            altered = json.loads(original_status)
            altered["technical_retries_limit"] = 1
            status_path.write_text(json.dumps(altered))
            refused = invoke("recover", extra)
            self.assertEqual("uncertain", refused["status"], refused)
            self.assertFalse(list(operations.glob("same-run-recovery-*-request.json")))
        finally:
            status_path.write_bytes(original_status)
        for missing_limit, lower_bound in ((False, False), (True, False), (True, True)):
            try:
                altered = json.loads(original_status)
                if lower_bound:
                    altered["scope_reconciliation_retries_used"] = None
                    altered["scope_reconciliation_retries_used_at_least"] = 1
                else:
                    altered["scope_reconciliation_retries_used"] = 1
                if missing_limit:
                    altered.pop("scope_reconciliation_retries_limit", None)
                status_path.write_text(json.dumps(altered))
                refused = invoke("recover", extra)
                self.assertEqual("uncertain", refused["status"], refused)
                self.assertFalse(list(operations.glob("same-run-recovery-*-request.json")))
            finally:
                status_path.write_bytes(original_status)
        original_source = self.source.read_bytes()
        try:
            self.source.write_bytes(original_source + b"external change\n")
            refused = invoke("recover", extra)
            self.assertEqual("uncertain", refused["status"], refused)
            self.assertFalse(list(operations.glob("same-run-recovery-*-request.json")))
        finally:
            self.source.write_bytes(original_source)
        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = list(pool.map(lambda _: invoke("recover", extra), range(2)))
        recovered = next((item for item in requests if item.get("status") == "recorded"), requests[0])
        while recovered["status"] in {"running", "uncertain"} and time.monotonic() < until:
            time.sleep(.1)
            recovered = invoke("recover", extra)
        self.assertEqual("recorded", recovered["status"], recovered)
        self.assertEqual(1, len(list(operations.glob("same-run-recovery-*-request.json"))))
        status = invoke("status")
        self.assertEqual("resume", status["diagnosis"]["next_action"], status)
        history = workflow.history(self.run / "api")
        history_before = [(path, path.read_bytes()) for _, path, _ in history]
        baseline = Path(history[-1][2]["baseline_dir"])
        baselines_before = {path: path.read_bytes() for path in baseline.rglob("*") if path.is_file()}
        self.assertTrue(baselines_before)
        with ThreadPoolExecutor(max_workers=2) as pool:
            resumed = list(pool.map(lambda _: invoke("resume"), range(2)))
        self.assertTrue(any(item.get("status") == "running" for item in resumed), resumed)
        try:
            while time.monotonic() < until:
                rows = workflow.history(self.run / "api")
                if any(row[2].get("status") == "implemented" for row in rows):
                    break
                time.sleep(.1)
            else:
                self.fail("Controller did not complete the original implementation")
            self.assertEqual("after\n", self.source.read_text())
            self.assertEqual(1, len(list(operations.glob(identifier + "-retry-*-task.json"))))
            self.assertTrue(all(path.read_bytes() == content for path, content in history_before))
            self.assertTrue(all(path.read_bytes() == content for path, content in baselines_before.items()))
            self.assertEqual(original_deadline, implementation.journal.autonomous_deadline(self.contract))
            self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        finally:
            supervisor.stop(self.contract)
    def wait_for_unavailable_dependency(self):
        deadline = time.monotonic() + 15
        while True:
            result = self.finish()
            diagnostic = result.get("diagnostic", {})
            if (diagnostic.get("status") != "unverified"
                    or "waiting for repository lock" not in diagnostic.get("reason", "")
                    or time.monotonic() >= deadline):
                return result
            time.sleep(.05)

    def test_host_diagnostic_does_not_follow_swapped_parent(self):
        safe = self.root / "safe-host"
        safe.mkdir()
        (safe / "codex").write_text("permitted")
        excluded = self.root / "excluded"
        excluded.mkdir()
        (excluded / "codex").write_text("private")
        original = self.root / "safe-host-saved"
        def swap(path, value):
            safe.rename(original)
            safe.symlink_to(excluded, target_is_directory=True)
            return safe / "codex"
        diagnostic = implementation.load("author_host_diagnostic")
        with patch.object(implementation.workflow, "guarded_resolve", side_effect=swap):
            with self.assertRaises(OSError):
                diagnostic.executable_condition(safe / "codex", workflow=implementation.workflow, value={})
        self.assertEqual("private", (excluded / "codex").read_text())

    def prepare_failed_launch(self):
        self.ready()
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        with patch.object(implementation.phase.agent_operation, "start", return_value=None):
            first = implementation.advance(*args, verify_models=False)
        self.assertEqual("running", first["status"], first)
        identifier = first["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("author worker failed before intent")
        return identifier, task

    def test_unstarted_author_retirement_binds_task_and_original_source(self):
        identifier, task = self.prepare_failed_launch()
        helper = implementation.load("author_preintent_retry")
        value = implementation.workflow.contract(self.contract)
        state_path = implementation.workflow.history(self.run / "api", value)[-1][1]
        self.assertTrue(helper.record(self.contract, value, "api", identifier, state_path,
                                      workflow=implementation.workflow, journal=implementation.journal,
                                      agent=implementation.phase.agent_operation))
        paths = helper.validate(self.contract, value, "api", identifier, state_path,
                                workflow=implementation.workflow, journal=implementation.journal,
                                agent=implementation.phase.agent_operation)
        self.assertEqual(8, len(paths))
        with self.assertRaisesRegex(ValueError, "already been retired"):
            implementation.journal.start_worker(self.run / "operations", identifier, task["argv"], self.project,
                                                 task["prompt"], locks=task["locks"], policy_contract=self.contract)
        (self.run / "operations" / (identifier + "-worker-stderr")).write_text("tampered")
        with self.assertRaisesRegex(ValueError, "retry evidence changed"):
            helper.validate(self.contract, value, "api", identifier, state_path,
                            workflow=implementation.workflow, journal=implementation.journal,
                            agent=implementation.phase.agent_operation)

    def test_changed_user_source_is_not_replaced_or_retired(self):
        identifier, _ = self.prepare_failed_launch()
        self.source.write_text("user changed this file\n")
        helper = implementation.load("author_preintent_retry")
        value = implementation.workflow.contract(self.contract)
        state_path = implementation.workflow.history(self.run / "api", value)[-1][1]
        with self.assertRaisesRegex(ValueError, "source changed"):
            helper.record(self.contract, value, "api", identifier, state_path,
                          workflow=implementation.workflow, journal=implementation.journal,
                          agent=implementation.phase.agent_operation)
        self.assertEqual("user changed this file\n", self.source.read_text())
        self.assertFalse(helper.paths(self.contract, identifier)[0].exists())

    def test_author_recovers_a_confirmed_preintent_failure(self):
        self.ready()
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        with patch.object(implementation.phase.agent_operation, "start", return_value=None):
            first = implementation.advance(*args, verify_models=False)
        self.assertEqual("running", first["status"], first)
        identifier = first["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("author worker failed before intent")
        deadline, result = time.monotonic() + 120, first
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = implementation.advance(*args, verify_models=False)
            time.sleep(.02)
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("after\n", self.source.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        diagnostic = operations / (identifier + "-worker-stderr")
        diagnostic.write_text("altered after completion")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_preintent_failure_obeys_technical_retry_budget(self):
        self.c["autonomy"]["technical_retries"] = 0
        self.save("contract.json", self.c)
        identifier, _ = self.prepare_failed_launch()
        result = self.finish()
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Implementation technical retries exhausted", result["reason"])
        self.assertEqual("before\n", self.source.read_text())
        self.assertFalse(list((self.run / "operations").glob(identifier + "-retry-*-task.json")))

    def test_host_diagnostic_does_not_wait_indefinitely_for_locks(self):
        self.c["autonomy"]["technical_retries"] = 0
        self.save("contract.json", self.c)
        identifier, _ = self.prepare_failed_launch()
        self.assertEqual("blocked", self.finish()["status"])
        self.executable.chmod(0o644)
        self.addCleanup(self.executable.chmod, 0o755)
        value = implementation.workflow.contract(self.contract)
        locks = implementation.workflow.repo_handoffs.consumer_locks(value, "api", workflow=implementation.workflow,
                                                                      journal=implementation.journal)
        descriptors = implementation.journal.acquire_repository_locks(locks)
        try:
            started = time.monotonic()
            result = implementation.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
            self.assertLess(time.monotonic() - started, 5)
            self.assertEqual("blocked", result["status"])
            self.assertEqual("unverified", result["diagnostic"]["status"])
        finally:
            for descriptor in descriptors:
                os.close(descriptor)
        descriptor = os.open(self.run, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            started = time.monotonic()
            result = implementation.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
            self.assertLess(time.monotonic() - started, 5)
            self.assertEqual("blocked", result["status"])
            self.assertEqual("unverified", result["diagnostic"]["status"])
        finally:
            os.close(descriptor)
        self.assertFalse(list((self.run / "operations").glob(identifier + "-host-*.json")))

    def test_host_diagnostic_guards_lock_paths_before_acquisition(self):
        self.c["autonomy"]["technical_retries"] = 0
        self.save("contract.json", self.c)
        self.prepare_failed_launch()
        self.assertEqual("blocked", self.finish()["status"])
        self.executable.chmod(0o644)
        self.addCleanup(self.executable.chmod, 0o755)
        original_guard = implementation.runtime.guard
        def guarded(contract, paths):
            if any("ship-workflow-locks-" in str(path) for path in paths):
                raise ValueError("lock path is excluded")
            return original_guard(contract, paths)
        with patch.object(implementation.runtime, "guard", side_effect=guarded), \
             patch.object(implementation.journal, "acquire_repository_locks") as acquire:
            result = implementation.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
        self.assertEqual("blocked", result["status"])
        self.assertEqual("unverified", result["diagnostic"]["status"])
        self.assertIn("excluded", result["diagnostic"]["reason"])
        acquire.assert_not_called()

    def test_exhausted_preintent_reports_host_condition_without_resetting_budget(self):
        self.c["autonomy"].update(technical_retries=0, recovery_retries=1)
        self.save("contract.json", self.c)
        identifier, task = self.prepare_failed_launch()
        self.assertEqual("blocked", self.finish()["status"])
        before = workflow.history(self.run / "api")
        self.executable.chmod(0o644)
        self.addCleanup(self.executable.chmod, 0o755)
        lock_path = self.run / "operations" / (identifier + ".lock")
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            live = implementation.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
            self.assertEqual("running", live["status"])
            self.assertFalse(list((self.run / "operations").glob(identifier + "-host-*.json")))
        finally:
            os.close(descriptor)
        result = self.finish()
        self.assertEqual("blocked", result["status"])
        self.assertEqual((0, 0), (result["technical_retries_used"], result["technical_retries_limit"]))
        self.assertEqual("not-executable", result["diagnostic"]["condition"])
        self.assertEqual(task["argv"][0], result["diagnostic"]["executable"])
        evidence = result["diagnostic"]["retirement_evidence"]
        observation = json.loads(Path(evidence["path"]).read_text())
        self.assertEqual(identifier, observation["phase_id"])
        self.assertEqual(str(before[-1][1]), observation["state_path"])
        self.assertEqual(workflow.sha(evidence["path"]), evidence["sha256"])
        again = self.finish()["diagnostic"]
        self.assertEqual(evidence, again["retirement_evidence"])
        self.assertEqual(result["diagnostic"]["condition"], again["condition"])
        self.assertEqual(before, workflow.history(self.run / "api"))
        self.source.write_text("user changed this file\n")
        changed_source = self.finish()
        self.assertEqual("unverified", changed_source["diagnostic"]["status"])
        self.assertEqual("user changed this file\n", self.source.read_text())
        self.source.write_text("before\n")
        self.executable.chmod(0o755)
        available = self.finish()
        self.assertEqual("available", available["diagnostic"]["condition"])
        self.assertEqual(evidence, available["diagnostic"]["retirement_evidence"])
        self.assertEqual(before, workflow.history(self.run / "api"))
        self.assertFalse(list((self.run / "operations").glob(identifier + "-retry-*-task.json")))
        backup = self.executable.with_name("codex-saved")
        self.executable.rename(backup)
        try:
            missing = self.finish()
            self.assertEqual("missing", missing["diagnostic"]["condition"])
            self.assertEqual(evidence, missing["diagnostic"]["retirement_evidence"])
        finally:
            backup.rename(self.executable)
        self.executable.chmod(0o644)
        recurring = self.finish()
        self.assertEqual("not-executable", recurring["diagnostic"]["condition"])
        self.assertEqual(evidence, recurring["diagnostic"]["retirement_evidence"])
        altered = dict(observation)
        altered["diagnostic_sha256"] = "0" * 64
        Path(evidence["path"]).write_text(json.dumps(altered))
        with self.assertRaises(ValueError):
            self.finish()

    def test_exhausted_author_host_probe_binds_real_correction(self):
        self.c["autonomy"].update(technical_retries=0, recovery_retries=1)
        self.save("contract.json", self.c)
        identifier, _ = self.prepare_failed_launch()
        self.assertEqual("blocked", self.finish()["status"])
        self.executable.chmod(0o644)
        self.addCleanup(self.executable.chmod, 0o755)
        blocked = self.wait_for_unavailable_dependency()
        self.assertEqual("blocked", blocked["status"], blocked)
        self.assertEqual("unavailable", blocked.get("dependency_observation", {}).get("status"), blocked)
        self.assertTrue(blocked["blocker"].startswith("recovery-probe-"))
        probe = implementation.load("recovery_probe")
        gates = probe.gates_module()
        probe_task = json.loads((self.run / "operations" / (blocked["blocker"] + "-recovery-probe-task.json")).read_text())
        with patch.object(probe, "gates_module", return_value=gates), \
             patch.object(gates.journal, "acquire_repository_locks", side_effect=TimeoutError) as acquire:
            waiting = probe.observe(self.contract, "api", probe_task["state_path"], identifier,
                                    probe.author_adapter().CHECK_ID, "before")
        self.assertEqual("running", waiting["status"], waiting)
        self.assertIsNotNone(acquire.call_args.kwargs["deadline"])
        self.executable.chmod(0o755)
        ledger = implementation.load("recovery_ledger")
        with patch.object(ledger.probe, "observe", return_value={"status": "running", "reason": "Waiting for locks"}):
            waiting = ledger.recover(self.contract, blocked["blocker"], "Restored author host executable")
        self.assertEqual("running", waiting["status"], waiting)
        self.assertEqual(0, waiting["recovery_retries_used"])
        self.assertFalse(list((self.run / "operations").glob("same-run-recovery-*-request.json")))
        def request(_):
            return ledger.recover(self.contract, blocked["blocker"], "Restored author host executable")
        with ThreadPoolExecutor(max_workers=4) as pool:
            joined = list(pool.map(request, range(4)))
        self.assertTrue(all(item["recovery"] == 1 for item in joined), joined)
        until = time.monotonic() + 30
        while time.monotonic() < until:
            recovered = ledger.recover(self.contract, blocked["blocker"], "Restored author host executable")
            if recovered["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual("recorded", recovered["status"], recovered)
        self.assertEqual(1, recovered["recovery_retries_used"])
        self.assertTrue((self.run / "operations" / (identifier + "-author-retired.json")).exists())
        proof = implementation.load("author_recovery_proof")
        value = workflow.contract(self.contract)
        state_hash = identifier.removeprefix("auto-implement-")
        self.assertIsNotNone(proof.successful(self.contract, value, "api", state_hash, identifier, live=True, guard_path=workflow.guard_path))
        excluded_module = Path(implementation.__file__).with_name("agent_implementation_retry.py")
        inherited_module = workflow.with_read_policy(value, ((str(excluded_module.parent), (excluded_module.name,)),))
        with patch("importlib.util.spec_from_file_location", wraps=importlib.util.spec_from_file_location) as loaded:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                proof.successful(self.contract, inherited_module, "api", state_hash, identifier, live=False,
                                 guard_path=workflow.guard_path)
            self.assertNotIn(str(excluded_module), [str(call.args[1]) for call in loaded.call_args_list if len(call.args) > 1])
        after = json.loads(Path(recovered["result_path"]).read_text())["after_path"]
        after_id = json.loads(Path(after).read_text())["operation"]
        locked = []
        try:
            for operation in (blocked["blocker"], after_id):
                descriptor = os.open(self.run / "operations" / (operation + ".lock"), os.O_RDWR)
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked.append(descriptor)
            self.assertIsNotNone(proof.successful(self.contract, value, "api", state_hash, identifier, live=False, guard_path=workflow.guard_path))
            output = self.run / "operations" / (after_id + "-stdout")
            original = output.read_bytes()
            try:
                output.write_bytes(original + b"tampered")
                with self.assertRaises(ValueError):
                    proof.successful(self.contract, value, "api", state_hash, identifier, live=False, guard_path=workflow.guard_path)
            finally:
                output.write_bytes(original)
        finally:
            for descriptor in locked:
                os.close(descriptor)
        locks = workflow.repo_handoffs.consumer_locks(value, "api", workflow=workflow, journal=implementation.journal)
        descriptors = implementation.journal.acquire_repository_locks(locks)
        try:
            started = time.monotonic()
            rejoined = probe.observe(self.contract, "api", probe_task["state_path"], identifier,
                                     probe.author_adapter().CHECK_ID, "after", "Restored author host executable")
            self.assertEqual("available", rejoined["status"], rejoined)
            self.assertEqual(after_id, rejoined["operation"])
            with self.assertRaises(TimeoutError):
                proof.successful(self.contract, value, "api", state_hash, identifier, live=True, guard_path=workflow.guard_path)
            self.assertLess(time.monotonic() - started, 5)
        finally:
            for descriptor in descriptors:
                os.close(descriptor)
        excluded = self.run / "api" / "state-1.json"
        inherited = workflow.with_read_policy(value, ((str(self.run), ("api/state-1.json",)),))
        with patch("os.open", wraps=os.open) as opened:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                proof.successful(self.contract, inherited, "api", state_hash, identifier, live=True, guard_path=workflow.guard_path)
            self.assertNotIn(excluded.name, [str(call.args[0]) for call in opened.call_args_list])
        finished = self.finish()
        self.assertEqual("implemented", finished["status"], finished)
        self.assertEqual(0, finished["technical_retries_used"])
        self.assertTrue(finished["phase_id"].endswith("-retry-1"))
        self.assertEqual("after\n", self.source.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        event = workflow.history(self.run / "api")[-1][2]
        self.assertIn(recovered["recovery_path"], event["artifact_hashes"])
        self.assertIn(recovered["result_path"], event["artifact_hashes"])
        for excluded in (Path(recovered["recovery_path"]), self.run / "telemetry" / (identifier + "-start.json")):
            inherited = workflow.with_read_policy(value, ((str(self.run), (str(excluded.relative_to(self.run)),)),))
            with self.subTest(excluded=excluded), patch("os.open", wraps=os.open) as opened:
                with self.assertRaisesRegex(ValueError, "read_excludes"):
                    proof.successful(self.contract, inherited, "api", identifier.removeprefix("auto-implement-"),
                                     identifier, live=False, guard_path=workflow.guard_path)
                self.assertNotIn(excluded.name, [str(call.args[0]) for call in opened.call_args_list])
        with patch.object(sys, "executable", str(self.project / "different-python")):
            self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_failed_author_host_correction_exhausts_recovery_without_restarting(self):
        self.c["autonomy"].update(technical_retries=0, recovery_retries=1)
        self.save("contract.json", self.c)
        identifier, _ = self.prepare_failed_launch()
        self.assertEqual("blocked", self.finish()["status"])
        self.executable.chmod(0o644)
        self.addCleanup(self.executable.chmod, 0o755)
        blocked = self.wait_for_unavailable_dependency()
        ledger = implementation.load("recovery_ledger")
        until = time.monotonic() + 30
        while time.monotonic() < until:
            result = ledger.recover(self.contract, blocked["blocker"], "Attempted host repair")
            if result["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("unavailable", result["observation"]["status"])
        self.executable.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "Recovery budget exhausted"):
            ledger.recover(self.contract, blocked["blocker"], "Made host executable")
        self.assertEqual("blocked", self.finish()["status"])
        self.assertFalse(list((self.run / "operations").glob(identifier + "-retry-*-task.json")))

    def test_unstarted_author_probe_rejects_replaced_interpreter(self):
        self.c["autonomy"].update(technical_retries=0, recovery_retries=1)
        self.save("contract.json", self.c)
        identifier, _ = self.prepare_failed_launch()
        self.assertEqual("blocked", self.finish()["status"])
        marker = self.run / "operations" / (identifier + "-author-retired.json")
        state_path = json.loads(marker.read_text())["state_path"]
        probe = implementation.load("recovery_probe")
        gates = probe.gates_module()
        check = probe.author_adapter().CHECK_ID
        with patch.object(probe, "gates_module", return_value=gates), \
             patch.object(gates.journal, "start_worker", return_value=None):
            initial = probe.observe(self.contract, "api", state_path, identifier, check, "before")
        self.assertEqual("running", initial["status"])
        task_path = self.run / "operations" / (initial["operation"] + "-recovery-probe-task.json")
        task = json.loads(task_path.read_text())
        task["argv"][0] = str(self.project / "different-interpreter")
        task_path.write_text(json.dumps(task))
        with self.assertRaisesRegex(ValueError, "interpreter differs"):
            probe.preflight(self.contract, task["id"], task["argv"], task["cwd"], None, task["locks"], task["deadline"],
                            execution=True)
        with patch.object(probe, "gates_module", return_value=gates), \
             patch.object(gates.journal, "start_worker") as start:
            with self.assertRaisesRegex(ValueError, "interpreter differs"):
                probe.observe(self.contract, "api", state_path, identifier, check, "before")
        start.assert_not_called()

    def test_pending_author_recovery_rejects_replaced_after_interpreter(self):
        self.c["autonomy"].update(technical_retries=0, recovery_retries=1)
        self.save("contract.json", self.c)
        identifier, _ = self.prepare_failed_launch()
        self.assertEqual("blocked", self.finish()["status"])
        self.executable.chmod(0o644)
        self.addCleanup(self.executable.chmod, 0o755)
        blocked = self.wait_for_unavailable_dependency()
        self.assertEqual("unavailable", blocked.get("dependency_observation", {}).get("status"), blocked)
        self.executable.chmod(0o755)
        ledger = implementation.load("recovery_ledger")
        observe = ledger.probe.observe
        reason = "Restored author host executable"
        operations = self.run / "operations"
        before = json.loads((operations / (blocked["blocker"] + "-recovery-probe-task.json")).read_text())
        after_id = ledger.probe.identifier(before["state_sha256"], identifier, before["check_id"], "after", reason)
        with self.assertRaisesRegex(ValueError, "no pending recovery request"):
            ledger.probe.observe(self.contract, "api", before["state_path"], identifier, before["check_id"], "after", reason)
        self.assertFalse((operations / (after_id + "-recovery-probe-task.json")).exists())
        def reserve_without_after(*args):
            return {"status": "running"} if args[5] == "after" else observe(*args)
        with patch.object(ledger.probe, "observe", side_effect=reserve_without_after):
            pending = ledger.recover(self.contract, blocked["blocker"], reason)
        self.assertEqual("running", pending["status"], pending)
        after = {**before, "id": after_id, "boundary": "after", "reason": reason,
                 "argv": [str(self.project / "different-interpreter"), *before["argv"][1:]]}
        (operations / (after_id + "-recovery-probe-task.json")).write_text(json.dumps(after))
        with self.assertRaisesRegex(ValueError, "interpreter differs"):
            ledger.probe.preflight(self.contract, after_id, after["argv"], after["cwd"], None, after["locks"],
                                   after["deadline"], execution=True)
        unresolved = ledger.recover(self.contract, blocked["blocker"], reason)
        self.assertEqual("uncertain", unresolved["status"], unresolved)
        self.assertTrue(unresolved["reconciliation_required"], unresolved)
        self.assertIn("interpreter differs", unresolved["reason"])
        self.assertFalse((operations / (after_id + "-worker-request.json")).exists())
        after["argv"] = before["argv"]
        (operations / (after_id + "-recovery-probe-task.json")).write_text(json.dumps(after))
        with self.assertRaisesRegex(ValueError, "predates its recovery request"):
            ledger.probe.preflight(self.contract, after_id, after["argv"], after["cwd"], None, after["locks"],
                                   after["deadline"], execution=True)
        created = datetime.now(timezone.utc)
        after["created_at"] = created.isoformat()
        after["deadline"] = (created + timedelta(seconds=10)).isoformat()
        (operations / (after_id + "-recovery-probe-task.json")).write_text(json.dumps(after))
        observation_path = operations / (blocked["blocker"] + "-observation.json")
        observation = json.loads(observation_path.read_text())
        observation["unsealed_change"] = True
        observation_path.write_text(json.dumps(observation))
        with self.assertRaisesRegex(ValueError, "does not bind its blocker"):
            ledger.probe.preflight(self.contract, after_id, after["argv"], after["cwd"], None, after["locks"],
                                   after["deadline"], execution=True)
        self.assertFalse((operations / (after_id + "-worker-request.json")).exists())

    def test_preintent_then_failed_author_preserves_both_attempts(self):
        identifier, _ = self.prepare_failed_launch()
        marker = self.project / "failed-author"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' for event in [{"type":"thread.started","thread_id":"failed-writer"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + first))
        result = self.finish()
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(2, result["technical_retries_used"])
        self.assertTrue((self.run / "operations" / (identifier + "-author-retired.json")).exists())
        self.assertTrue((self.run / "api/author" / (identifier + "-retry-1") / "retry-decision.json").exists())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_failed_author_then_preintent_preserves_both_attempts(self):
        self.ready()
        marker = self.project / "failed-author"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' for event in [{"type":"thread.started","thread_id":"failed-writer"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + first))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        actual_start = implementation.phase.agent_operation.start
        def intercept(*args, **kwargs):
            if "-retry-1" in args[1]:
                return None
            return actual_start(*args, **kwargs)
        deadline = time.monotonic() + 120
        with patch.object(implementation.phase.agent_operation, "start", side_effect=intercept):
            while time.monotonic() < deadline:
                result = implementation.advance(*args, verify_models=False)
                if "-retry-1" in result.get("phase_id", ""):
                    break
                self.assertEqual("running", result["status"], result)
                time.sleep(.02)
            else:
                self.fail("Retry did not start")
        identifier = result["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("retry failed before intent")
        result = self.finish()
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(2, result["technical_retries_used"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_failed_author_then_host_recovery_preserves_retry_history(self):
        self.c["autonomy"].update(technical_retries=1, recovery_retries=1)
        self.save("contract.json", self.c)
        self.ready()
        marker = self.project / "failed-author"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' for event in [{"type":"thread.started","thread_id":"failed-writer"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + first))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        actual_start = implementation.phase.agent_operation.start
        def intercept(*args, **kwargs):
            return None if "-retry-1" in args[1] else actual_start(*args, **kwargs)
        deadline = time.monotonic() + 120
        with patch.object(implementation.phase.agent_operation, "start", side_effect=intercept):
            while time.monotonic() < deadline:
                result = implementation.advance(*args, verify_models=False)
                if "-retry-1" in result.get("phase_id", ""):
                    break
                self.assertEqual("running", result["status"], result)
                time.sleep(.02)
            else:
                self.fail("Retry did not start")
        identifier = result["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("retry failed before intent")
        self.assertEqual("blocked", self.finish()["status"])
        self.executable.chmod(0o644)
        self.addCleanup(self.executable.chmod, 0o755)
        blocked = self.wait_for_unavailable_dependency()
        self.assertEqual("unavailable", blocked.get("dependency_observation", {}).get("status"), blocked)
        self.executable.chmod(0o755)
        ledger = implementation.load("recovery_ledger")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            recovery = ledger.recover(self.contract, blocked["blocker"], "Restored author host executable")
            if recovery["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual("recorded", recovery["status"], recovery)
        result = self.finish()
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertTrue(result["phase_id"].endswith("-retry-2"))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        prior = identifier.removesuffix("-retry-1")
        boundary = json.loads((self.run / "telemetry" / (prior + "-end.json")).read_text())
        protected = operations / (prior + "-stdout")
        policy = ((str(self.run), (str(protected.relative_to(self.run)),)),)
        agent = implementation.load("agent_operation")
        with patch("os.open", wraps=os.open) as opened:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                agent.inspect(operations, prior, recorded_end=boundary, read_policy=lambda _: policy)
            self.assertNotIn(protected.name, [str(call.args[0]) for call in opened.call_args_list])
        lock = os.open(operations / (prior + ".lock"), os.O_RDWR)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch("os.open", wraps=os.open) as opened:
                with self.assertRaisesRegex(ValueError, "read_excludes"):
                    agent.inspect(operations, prior, recorded_end=boundary, read_policy=lambda _: policy)
                self.assertNotIn(protected.name, [str(call.args[0]) for call in opened.call_args_list])
        finally:
            os.close(lock)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([AuthorPreintentReproductionTests("test_bound_controller_recovers_exhausted_author_on_same_run"),
                               AuthorPreintentReproductionTests("test_author_recovers_a_confirmed_preintent_failure"),
                               AuthorPreintentReproductionTests("test_host_diagnostic_does_not_follow_swapped_parent"),
                               AuthorPreintentReproductionTests("test_unstarted_author_retirement_binds_task_and_original_source"),
                               AuthorPreintentReproductionTests("test_changed_user_source_is_not_replaced_or_retired"),
                               AuthorPreintentReproductionTests("test_preintent_failure_obeys_technical_retry_budget"),
                               AuthorPreintentReproductionTests("test_host_diagnostic_does_not_wait_indefinitely_for_locks"),
                               AuthorPreintentReproductionTests("test_host_diagnostic_guards_lock_paths_before_acquisition"),
                               AuthorPreintentReproductionTests("test_exhausted_preintent_reports_host_condition_without_resetting_budget"),
                               AuthorPreintentReproductionTests("test_exhausted_author_host_probe_binds_real_correction"),
                               AuthorPreintentReproductionTests("test_failed_author_host_correction_exhausts_recovery_without_restarting"),
                               AuthorPreintentReproductionTests("test_unstarted_author_probe_rejects_replaced_interpreter"),
                               AuthorPreintentReproductionTests("test_pending_author_recovery_rejects_replaced_after_interpreter"),
                               AuthorPreintentReproductionTests("test_preintent_then_failed_author_preserves_both_attempts"),
                               AuthorPreintentReproductionTests("test_failed_author_then_preintent_preserves_both_attempts"),
                               AuthorPreintentReproductionTests("test_failed_author_then_host_recovery_preserves_retry_history")])
