"""A preflight worker that never recorded intent may be retried safely."""

import json
import fcntl
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

from test_autonomous_gates import AutonomousGateTests, gates, workflow


class PreflightPreintentRetryTests(AutonomousGateTests):
    def test_mixed_legacy_and_bound_attempts_remain_locked_through_recovery(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
            "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
            "gate_fix_limit": 3, "technical_retries": 1, "preflight_recovery_retries": 1,
            "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", "raise SystemExit(1)"]}
        self.save("contract.json", self.c)
        self.move("initialized")
        selected = workflow.sha(self.contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        original_start = gates.journal.start_worker
        initial = []
        def legacy_first(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            if not initial:
                initial.append(identifier)
                launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
                          "stdin_sha256": None, "locks": locks, "policy_contract": policy_contract}
                (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
                (directory / (identifier + "-worker-stderr")).write_text("failed before intent")
                return None
            return original_start(directory, identifier, argv, cwd, stdin, locks,
                                  policy_contract=policy_contract, deadline=deadline)
        with gates.runtime.state.controller_binding.scope(self.contract, policy, selected):
            with patch.object(gates.journal, "start_worker", side_effect=legacy_first):
                failed = self.finish_preflight()
            self.assertEqual("blocked", failed["status"], failed)
            self.assertEqual(initial[0] + "-retry-1", failed["phase_id"])
            operations = self.run / "operations"
            legacy_lock = operations / (initial[0] + ".lock")
            original_publish = gates.journal.publish
            checked = []
            def verify_legacy_lock_held(path, value, **kwargs):
                if str(path).endswith("-recovery-1.json"):
                    verify = kwargs["before_link"]
                    def check_then_verify():
                        descriptor = os.open(legacy_lock, os.O_RDONLY | os.O_NOFOLLOW)
                        try:
                            with self.assertRaises(BlockingIOError):
                                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            checked.append(True)
                        finally:
                            os.close(descriptor)
                        verify()
                    kwargs["before_link"] = check_then_verify
                return original_publish(path, value, **kwargs)
            with patch.object(gates.journal, "publish", side_effect=verify_legacy_lock_held):
                recovery = gates.record_preflight_recovery(self.project, self.contract, "api", "Fixed the environment",
                                                           inherited_policy=policy, expected_contract_sha256=selected)
            self.assertEqual([True], checked)
            self.assertEqual(1, recovery["recovery"])

    def test_preflight_recovery_deadline_is_checked_at_publication(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
            "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
            "gate_fix_limit": 3, "technical_retries": 0, "preflight_recovery_retries": 1,
            "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", "raise SystemExit(1)"]}
        self.save("contract.json", self.c)
        self.move("initialized")
        selected = workflow.sha(self.contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        with gates.runtime.state.controller_binding.scope(self.contract, policy, selected):
            failed = self.finish_preflight()
            self.assertEqual("blocked", failed["status"], failed)
            deadline = datetime.now(timezone.utc)
            times = [deadline + timedelta(hours=1)] * 3 + [deadline - timedelta(seconds=1)]
            with patch.object(gates.journal, "autonomous_deadline", side_effect=times) as observed:
                with self.assertRaisesRegex(ValueError, "deadline reached"):
                    gates.record_preflight_recovery(self.project, self.contract, "api", "Fixed the environment",
                                                    inherited_policy=policy, expected_contract_sha256=selected)
            self.assertEqual(4, observed.call_count)
            self.assertFalse((self.run / "operations" / (failed["phase_id"] + "-recovery-1.json")).exists())

    def test_bound_recovery_does_not_publish_when_original_worker_lock_changes(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
            "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
            "gate_fix_limit": 3, "technical_retries": 0, "preflight_recovery_retries": 1,
            "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", "raise SystemExit(1)"]}
        self.save("contract.json", self.c)
        self.move("initialized")
        selected = workflow.sha(self.contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        with gates.runtime.state.controller_binding.scope(self.contract, policy, selected):
            failed = self.finish_preflight()
            self.assertEqual("blocked", failed["status"], failed)
            identifier = failed["phase_id"]
            operations = self.run / "operations"
            lock = operations / (identifier + ".lock")
            original_publish = gates.journal.publish
            invoked = []
            def replace_before_recovery_link(path, value, **kwargs):
                if str(path).endswith("-recovery-1.json"):
                    verify = kwargs["before_link"]
                    def replace_then_verify():
                        invoked.append(True)
                        lock.unlink()
                        lock.touch(mode=0o600)
                        verify()
                    kwargs["before_link"] = replace_then_verify
                return original_publish(path, value, **kwargs)
            with patch.object(gates.journal, "publish", side_effect=replace_before_recovery_link):
                with self.assertRaisesRegex(ValueError, "lock.*changed"):
                    gates.record_preflight_recovery(self.project, self.contract, "api", "Fixed the environment",
                                                    inherited_policy=policy, expected_contract_sha256=selected)
            self.assertEqual([True], invoked)
            self.assertFalse((operations / (identifier + "-recovery-1.json")).exists())
            self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])

    def test_bound_recovery_detects_lock_change_after_marker_link(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
            "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
            "gate_fix_limit": 3, "technical_retries": 0, "preflight_recovery_retries": 1,
            "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", "raise SystemExit(1)"]}
        self.save("contract.json", self.c)
        self.move("initialized")
        selected = workflow.sha(self.contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        with gates.runtime.state.controller_binding.scope(self.contract, policy, selected):
            failed = self.finish_preflight()
            operations = self.run / "operations"
            lock = operations / (failed["phase_id"] + ".lock")
            original_publish = gates.journal.publish
            def replace_after_link(path, value, **kwargs):
                result = original_publish(path, value, **kwargs)
                if str(path).endswith("-recovery-1.json"):
                    lock.unlink()
                    lock.touch(mode=0o600)
                return result
            with patch.object(gates.journal, "publish", side_effect=replace_after_link):
                with self.assertRaisesRegex(ValueError, "lock.*changed"):
                    gates.record_preflight_recovery(self.project, self.contract, "api", "Fixed the environment",
                                                    inherited_policy=policy, expected_contract_sha256=selected)
            self.assertTrue((operations / (failed["phase_id"] + "-recovery-1.json")).exists())

    def test_bound_failed_preflight_recovery_seals_worker_lock_and_rechecks(self):
        fixed = self.project / "environment-fixed"
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
            "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
            "gate_fix_limit": 3, "technical_retries": 0, "preflight_recovery_retries": 1,
            "deadline_seconds": 86400}
        code = "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(fixed)) + ").exists() else 1)"
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", code]}
        self.save("contract.json", self.c)
        self.move("initialized")
        selected = workflow.sha(self.contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        with gates.runtime.state.controller_binding.scope(self.contract, policy, selected):
            failed = self.finish_preflight()
            self.assertEqual("blocked", failed["status"], failed)
            identifier = failed["phase_id"]
            identity = self.run / "operations" / (identifier + "-worker-lock.json")
            self.assertTrue(identity.is_file())
            fixed.touch()
            def recover(reason):
                return gates.record_preflight_recovery(self.project, self.contract, "api", reason,
                                                       inherited_policy=policy, expected_contract_sha256=selected)
            with ThreadPoolExecutor(max_workers=2) as pool:
                requests = [pool.submit(recover, reason) for reason in ("Fixed the environment", "Same correction")]
                results = [request.result(timeout=60) for request in requests]
            recovery, repeated = sorted(results, key=lambda item: bool(item.get("rejoined")))
            record = json.loads(Path(recovery["recovery_path"]).read_text())
            self.assertEqual(workflow.sha(identity), record["artifact_hashes"][str(identity)])
            self.assertTrue(repeated["rejoined"])
            self.assertEqual(recovery["recovery_path"], repeated["recovery_path"])
            self.assertIn(record["reason"], {"Fixed the environment", "Same correction"})
            with patch.object(gates, "inspect_preflight_worker", return_value={"status": "running"}):
                with self.assertRaisesRegex(ValueError, "active or unconfirmed"):
                    recover("Same correction")
            completed = self.finish_preflight()
            self.assertEqual("ready", completed["status"], completed)
            self.assertEqual((0, 1), (completed["technical_retries_used"], completed["preflight_recovery_retries_used"]))
        lock = self.run / "operations" / (identifier + ".lock")
        with lock.open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual("valid", workflow.validate_history(self.contract, "api", inherited_policy=policy,
                                                                 expected_sha256=selected)["status"])

    def test_replaced_operation_lock_cannot_retire_a_live_bound_preflight(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
            "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
            "gate_fix_limit": 3, "technical_retries": 1, "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime works", "argv": [sys.executable, "-c", "print('ready')"]}
        self.save("contract.json", self.c)
        self.move("initialized")
        selected = workflow.sha(self.contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        original_popen = subprocess.Popen
        children = []
        def held_worker(argv, **kwargs):
            if not children and str(argv[-1]).endswith("operation_journal.py"):
                child = original_popen([sys.executable, "-c",
                    "import sys,time; sys.stdin.buffer.read(); sys.stderr.write('pending\\n'); "
                    "sys.stderr.flush(); time.sleep(60)"], **kwargs)
                children.append(child)
                return child
            return original_popen(argv, **kwargs)
        def cleanup():
            for child in children:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=10)
        self.addCleanup(cleanup)
        args = (self.project, self.contract, "api")
        deadline = time.monotonic() + 30
        with gates.runtime.state.controller_binding.scope(self.contract, policy, selected), \
             patch.object(gates.journal.subprocess, "Popen", side_effect=held_worker):
            while not children and time.monotonic() < deadline:
                first = gates.advance(*args, kind="preflight")
                if not children:
                    time.sleep(.02)
        self.assertTrue(children, "preflight worker was not dispatched")
        identifier = first["phase_id"]
        operations = self.run / "operations"
        diagnostic = operations / (identifier + "-worker-stderr")
        while (not diagnostic.exists() or not diagnostic.stat().st_size) and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(diagnostic.stat().st_size, "worker did not begin while retaining its lock")
        self.assertIsNone(children[0].poll())
        task = json.loads((operations / (identifier + "-gate-task.json")).read_text())
        lock = operations / (identifier + ".lock")
        lock.unlink()
        lock.touch(mode=0o600)
        with gates.runtime.state.controller_binding.scope(self.contract, policy, selected):
            value = workflow.contract(self.contract, inherited_policy=policy, expected_sha256=selected)
            with self.assertRaisesRegex(ValueError, "lock identity changed"):
                gates.preintent_retry.record(self.contract, value, "api", identifier, task["state_sha256"],
                                             workflow=workflow, journal=gates.journal)
            observed = gates.journal.inspect_current(operations, identifier)
            self.assertEqual(("uncertain", "unverified"), (observed["status"], observed["binding_status"]))
        self.assertFalse((operations / (identifier + "-gate-retry.json")).exists())
        self.assertIsNone(children[0].poll())

    def test_new_bound_preflight_retirement_seals_original_worker_lock(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
            "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
            "gate_fix_limit": 3, "technical_retries": 1, "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime works", "argv": [sys.executable, "-c", "print('ready')"]}
        self.save("contract.json", self.c)
        self.move("initialized")
        selected = workflow.sha(self.contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        original_popen = subprocess.Popen
        children = []
        def preintent_failure(argv, **kwargs):
            if not children and str(argv[-1]).endswith("operation_journal.py"):
                child = original_popen([sys.executable, "-c",
                    "import sys; sys.stdin.buffer.read(); sys.stderr.write('worker failed before intent\\n')"], **kwargs)
                children.append(child)
                return child
            return original_popen(argv, **kwargs)
        def cleanup():
            for child in children:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=10)
        self.addCleanup(cleanup)
        args = (self.project, self.contract, "api")
        deadline = time.monotonic() + 90
        with gates.runtime.state.controller_binding.scope(self.contract, policy, selected), \
             patch.object(gates.journal.subprocess, "Popen", side_effect=preintent_failure):
            while not children and time.monotonic() < deadline:
                first = gates.advance(*args, kind="preflight")
                if not children:
                    time.sleep(.02)
        self.assertTrue(children, "preflight worker was not dispatched")
        self.assertEqual(0, children[0].wait(timeout=20))
        identifier = first["phase_id"]
        operations = self.run / "operations"
        launch = json.loads((operations / (identifier + "-worker-request.json")).read_text())
        identity = operations / (identifier + "-worker-lock.json")
        self.assertEqual(workflow.sha(identity), launch["worker_lock_sha256"])
        result = first
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            with gates.runtime.state.controller_binding.scope(self.contract, policy, selected):
                result = gates.advance(*args, kind="preflight")
            if result["status"] in {"running", "uncertain"}:
                time.sleep(.05)
        self.assertEqual("ready", result["status"], result)
        retirement = operations / (identifier + "-gate-retry.json")
        self.assertEqual(launch["worker_lock_sha256"], json.loads(retirement.read_text())["worker_lock_sha256"])
        seals = workflow.history(self.run / "api")[-1][2]["artifact_hashes"]
        self.assertEqual(workflow.sha(identity), seals[str(identity)])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api", inherited_policy=policy,
                                                             expected_sha256=selected)["status"])

    def test_bound_retired_worker_binding_is_sealed_for_prerequisite(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
            "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
            "gate_fix_limit": 3, "technical_retries": 1, "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime works", "argv": [sys.executable, "-c", "print('ready')"]}
        self.c["prerequisites"] = [{"id": "prereq.exec", "repo": "api", "kind": "empirical",
            "verification": "fixture ready", "autonomous_check": True,
            "argv": [sys.executable, "-c", "print('fixture ready')"]}]
        self.save("contract.json", self.c)
        self.move("initialized")
        selected = workflow.sha(self.contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            current = gates.runtime.state.controller_binding.current()
            marker = directory / (identifier + "-worker-binding.json")
            gates.journal.publish(marker, gates.journal.worker_binding_record(identifier, current),
                                  policy_contract=policy_contract)
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
                      "stdin_sha256": None, "locks": locks, "policy_contract": policy_contract,
                      "worker_binding_sha256": workflow.sha(marker)}
            gates.journal.publish(directory / (identifier + "-worker-request.json"), launch, policy_contract=policy_contract)
            (directory / (identifier + "-worker-stderr")).write_text("failed before intent")
            return None
        args = (self.project, self.contract, "api")
        with gates.runtime.state.controller_binding.scope(self.contract, policy, selected), \
             patch.object(gates.journal, "start_worker", side_effect=fail):
            first = gates.advance(*args, kind="preflight")
        result, deadline = first, time.monotonic() + 90
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            with gates.runtime.state.controller_binding.scope(self.contract, policy, selected):
                result = gates.advance(*args, kind="preflight")
            if result["status"] in {"running", "uncertain"}:
                time.sleep(.05)
        self.assertEqual("ready", result["status"], result)
        marker = self.run / "operations" / (first["phase_id"] + "-worker-binding.json")
        retired = self.run / "operations" / (first["phase_id"] + "-gate-retry.json")
        seals = workflow.history(self.run / "api")[-1][2]["artifact_hashes"]
        self.assertEqual(workflow.sha(marker), seals[str(marker)])
        self.assertEqual(workflow.sha(retired), seals[str(retired)])
        marker.write_bytes(marker.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api", inherited_policy=policy, expected_sha256=selected)

    def test_recovery_seals_earlier_retired_worker_and_failed_probe(self):
        fixed = self.project / "environment-fixed"
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 1,
                              "preflight_recovery_retries": 1, "recovery_retries": 1, "deadline_seconds": 86400}
        code = "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(fixed)) + ").exists() else 1)"
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", code]}
        self.save("contract.json", self.c)
        self.move("initialized")

        def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd), "stdin_sha256": None,
                      "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("worker failed before intent")
            return None

        with patch.object(gates.journal, "start_worker", side_effect=fail):
            first = gates.advance(self.project, self.contract, "api", kind="preflight")
        result = self.finish_preflight()
        self.assertEqual("blocked", result["status"], result)
        fixed.touch()
        gates.record_preflight_recovery(self.project, self.contract, "api", "Fixed the environment")
        policy = ((str(self.repo.resolve()), ("private",)),)
        lock_path = self.run / "operations" / (first["phase_id"] + ".lock")
        with lock_path.open("r") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            with workflow.state.controller_binding.scope(self.contract, policy, workflow.sha(self.contract)):
                waiting = gates.advance(self.project, self.contract, "api", kind="preflight")
                self.assertEqual("running", waiting["status"])
                self.assertIn("lock is busy", waiting["reason"])
        late_intent = self.run / "operations" / (first["phase_id"] + "-intent.json")
        late_intent.write_text("{}")
        try:
            with workflow.state.controller_binding.scope(self.contract, policy, workflow.sha(self.contract)):
                with self.assertRaises(ValueError):
                    gates.advance(self.project, self.contract, "api", kind="preflight")
        finally:
            late_intent.unlink()
        with workflow.state.controller_binding.scope(self.contract, policy, workflow.sha(self.contract)):
            self.assertEqual("ready", self.finish_preflight()["status"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        diagnostic = self.run / "operations" / (first["phase_id"] + "-worker-stderr")
        diagnostic.write_text("tampered")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_preflight_recovery_retires_unstarted_workers_without_resetting_budget(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 0,
                              "preflight_recovery_retries": 2, "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", "print('ok')"]}
        self.save("contract.json", self.c)
        self.move("initialized")

        def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd), "stdin_sha256": None,
                      "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("preflight failed before intent")
            return None

        with patch.object(gates.journal, "start_worker", side_effect=fail):
            first = self.finish_preflight()
            self.assertEqual("blocked", first["status"], first)
            lock_path = self.run / "operations" / (first["phase_id"] + ".lock")
            with patch.object(gates.journal, "inspect", wraps=gates.journal.inspect) as inspect:
                with self.assertRaisesRegex(ValueError, "read_excludes"):
                    gates.record_preflight_recovery(
                        self.project, self.contract, "api", "Corrected worker launch",
                        inherited_policy=((str(self.run), ("operations/" + lock_path.name,)),),
                        expected_contract_sha256=workflow.sha(self.contract))
                self.assertFalse(any(call.args[1] == first["phase_id"] for call in inspect.call_args_list))
            with lock_path.open("r") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                with self.assertRaises(BlockingIOError):
                    gates.record_preflight_recovery(self.project, self.contract, "api", "Worker still holds its lock")
            recovery1 = gates.record_preflight_recovery(self.project, self.contract, "api", "Corrected worker launch")
            second = self.finish_preflight()
            self.assertEqual("blocked", second["status"], second)
            recovery2 = gates.record_preflight_recovery(self.project, self.contract, "api", "Corrected worker launch again")
        self.assertEqual((1, 2), (recovery1["recovery"], recovery2["recovery"]))
        for item in (recovery1, recovery2):
            self.assertEqual("preintent", json.loads(Path(item["recovery_path"]).read_text())["failure_kind"])
        result = self.finish_preflight()
        self.assertEqual("ready", result["status"], result)
        self.assertEqual((0, 2), (result["technical_retries_used"], result["preflight_recovery_retries_used"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        (self.run / "operations" / (first["phase_id"] + "-worker-stderr")).write_text("tampered")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_preflight_preintent_retry_budget_survives_resume(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", "print('ok')"]}
        self.save("contract.json", self.c)
        self.move("initialized")
        def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd), "stdin_sha256": None,
                      "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("preflight failed before intent")
            return None
        args = (self.project, self.contract, "api")
        result, deadline = {"status": "running"}, time.monotonic() + 120
        with patch.object(gates.journal, "start_worker", side_effect=fail):
            while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
                result = gates.advance(*args, kind="preflight")
                time.sleep(.02)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Preflight technical retries exhausted", result["reason"])
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("blocked", gates.advance(*args, kind="preflight")["status"])
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])

    def test_preflight_retries_and_seals_prior_failed_launch(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", "print('ok')"]}
        self.save("contract.json", self.c)
        self.move("initialized")

        def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd), "stdin_sha256": None,
                      "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("preflight failed before intent")
            return None

        args = (self.project, self.contract, "api")
        with patch.object(gates.journal, "start_worker", side_effect=fail):
            first = gates.advance(*args, kind="preflight")
        self.assertEqual("running", first["status"], first)
        deadline, result = time.monotonic() + 120, first
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = gates.advance(*args, kind="preflight")
            time.sleep(.02)
        self.assertEqual("ready", result["status"], result)
        self.assertTrue(result["phase_id"].endswith("-retry-1"), result)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        operations = self.run / "operations"
        task = json.loads((operations / (first["phase_id"] + "-gate-task.json")).read_text())
        with self.assertRaisesRegex(ValueError, "already been retired"):
            gates.journal.start_worker(operations, first["phase_id"], task["argv"], self.project,
                                       locks=task["locks"], policy_contract=self.contract)
        (operations / (first["phase_id"] + "-worker-stderr")).write_text("tampered")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([PreflightPreintentRetryTests("test_mixed_legacy_and_bound_attempts_remain_locked_through_recovery"),
                               PreflightPreintentRetryTests("test_bound_recovery_detects_lock_change_after_marker_link"),
                               PreflightPreintentRetryTests("test_preflight_recovery_deadline_is_checked_at_publication"),
                               PreflightPreintentRetryTests("test_bound_recovery_does_not_publish_when_original_worker_lock_changes"),
                               PreflightPreintentRetryTests("test_bound_failed_preflight_recovery_seals_worker_lock_and_rechecks"),
                               PreflightPreintentRetryTests("test_replaced_operation_lock_cannot_retire_a_live_bound_preflight"),
                               PreflightPreintentRetryTests("test_new_bound_preflight_retirement_seals_original_worker_lock"),
                               PreflightPreintentRetryTests("test_bound_retired_worker_binding_is_sealed_for_prerequisite"),
                               PreflightPreintentRetryTests("test_preflight_retries_and_seals_prior_failed_launch"),
                               PreflightPreintentRetryTests("test_preflight_preintent_retry_budget_survives_resume"),
                               PreflightPreintentRetryTests("test_preflight_recovery_retires_unstarted_workers_without_resetting_budget"),
                               PreflightPreintentRetryTests("test_recovery_seals_earlier_retired_worker_and_failed_probe")])
