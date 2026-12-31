"""Gate checks retry a confirmed launch failure without certifying it."""

import json
import sys
import time
import unittest
from unittest.mock import patch

from test_autonomous_gates import AutonomousGateTests, gates, workflow


class GatePreintentRetryTests(AutonomousGateTests):
    def test_retired_launch_and_dependency_recovery_keep_separate_budgets(self):
        marker = self.project / "gate-dependency-ready"
        code = "import pathlib,sys; sys.exit(0 if pathlib.Path(" + repr(str(marker)) + ").exists() else 7)"
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3, "technical_retries": 1,
                              "recovery_retries": 2, "deadline_seconds": 86400}
        self.c["required_gates"]["api"][0]["recovery_probe"] = {
            "argv": [sys.executable, "-I", "-B", "-c", code], "unavailable_exit_code": 7}
        self.reviewed(code)
        def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd), "stdin_sha256": None,
                      "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("gate failed before intent")
            return None
        with patch.object(gates.journal, "start_worker", side_effect=fail):
            first = gates.advance(self.project, self.contract, "api")
            recorded = gates.advance(self.project, self.contract, "api")
        self.assertEqual((1, 1), (recorded["technical_retries_used"], recorded["technical_retries_limit"]))
        failed = self.finish()
        self.assertTrue(failed["phase_id"].endswith("-retry-1"), failed)
        self.assertEqual("Declared check dependency is unavailable", failed["reason"])
        self.assertEqual((1, 1), (failed["technical_retries_used"], failed["technical_retries_limit"]))
        marker.touch()
        ledger = gates.load("recovery_ledger")
        until = time.monotonic() + 30
        while time.monotonic() < until:
            recovery = ledger.recover(self.contract, failed["blocker"], "Restored gate dependency")
            if recovery["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.02)
        self.assertEqual("recorded", recovery["status"], recovery)
        result = self.finish()
        self.assertEqual("gates-passed", result["status"], result)
        self.assertTrue(result["phase_id"].endswith("-retry-2"), result)
        self.assertEqual((1, 1), (result["technical_retries_used"], result["technical_retries_limit"]))
        state = workflow.history(self.run / "api")[-1][2]
        self.assertIn(str(self.run / "operations" / (first["phase_id"] + "-worker-stderr")), state["artifact_hashes"])
        self.assertIn(recovery["result_path"], state["artifact_hashes"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_gate_retry_budget_survives_resume(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        self.reviewed("print('ok')")
        def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd), "stdin_sha256": None,
                      "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("gate failed before intent")
            return None
        args = (self.project, self.contract, "api")
        result, deadline = {"status": "running"}, time.monotonic() + 120
        with patch.object(gates.journal, "start_worker", side_effect=fail):
            while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
                result = gates.advance(*args)
                time.sleep(.02)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Gate technical retries exhausted", result["reason"])
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("blocked", gates.advance(*args)["status"])
        self.assertEqual("reviewed", workflow.history(self.run / "api")[-1][2]["status"])

    def test_gate_retry_is_sealed_and_detects_tampering(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        self.reviewed("print('ok')")
        def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd), "stdin_sha256": None,
                      "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("gate failed before intent")
            return None
        args = (self.project, self.contract, "api")
        with patch.object(gates.journal, "start_worker", side_effect=fail):
            first = gates.advance(*args)
        self.assertEqual("running", first["status"], first)
        deadline, result = time.monotonic() + 120, first
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = gates.advance(*args)
            time.sleep(.02)
        self.assertEqual("gates-passed", result["status"], result)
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
    return unittest.TestSuite([GatePreintentRetryTests("test_retired_launch_and_dependency_recovery_keep_separate_budgets"),
                               GatePreintentRetryTests("test_gate_retry_is_sealed_and_detects_tampering"),
                               GatePreintentRetryTests("test_gate_retry_budget_survives_resume")])
