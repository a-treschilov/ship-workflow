"""A preflight worker that never recorded intent may be retried safely."""

import json
import fcntl
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

from test_autonomous_gates import AutonomousGateTests, gates, workflow


class PreflightPreintentRetryTests(AutonomousGateTests):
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
    return unittest.TestSuite([PreflightPreintentRetryTests("test_bound_retired_worker_binding_is_sealed_for_prerequisite"),
                               PreflightPreintentRetryTests("test_preflight_retries_and_seals_prior_failed_launch"),
                               PreflightPreintentRetryTests("test_preflight_preintent_retry_budget_survives_resume"),
                               PreflightPreintentRetryTests("test_preflight_recovery_retires_unstarted_workers_without_resetting_budget"),
                               PreflightPreintentRetryTests("test_recovery_seals_earlier_retired_worker_and_failed_probe")])
