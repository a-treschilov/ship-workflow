"""A pre-review worker failure before intent has a bounded, auditable retry."""

import json
import time
import unittest
from unittest.mock import patch

from test_autonomous_gates import AutonomousGateTests, gates, workflow


class PreReviewPreintentRetryTests(AutonomousGateTests):
    def test_busy_retirement_history_is_observed_without_a_new_worker(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        self.implemented("print('ok')")
        def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd), "stdin_sha256": None,
                      "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("failed before intent")
            return None
        original, calls = gates.check_attempt, []
        def select(*args, **kwargs):
            calls.append(True)
            if len(calls) == 3:
                raise BlockingIOError("worker lock busy")
            return original(*args, **kwargs)
        with patch.object(gates.journal, "start_worker", side_effect=fail) as worker, \
             patch.object(gates, "check_attempt", side_effect=select):
            gates.advance(self.project, self.contract, "api", kind="pre-review")
            result = gates.advance(self.project, self.contract, "api", kind="pre-review")
        self.assertEqual("running", result["status"])
        self.assertNotIn("reconciliation_required", result)
        self.assertNotIn("technical_retries_used", result)
        self.assertEqual(1, worker.call_count)

    def test_retirement_with_unreadable_budget_requires_reconciliation(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        self.implemented("print('ok')")
        def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd), "stdin_sha256": None,
                      "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("failed before intent")
            return None
        original, calls = gates.check_attempt, []
        def select(*args, **kwargs):
            calls.append(True)
            if len(calls) == 4:
                raise ValueError("retirement history unavailable")
            return original(*args, **kwargs)
        with patch.object(gates.journal, "start_worker", side_effect=fail) as worker, \
             patch.object(gates, "check_attempt", side_effect=select):
            gates.advance(self.project, self.contract, "api", kind="pre-review")
            with patch.object(gates.preintent_retry, "record", return_value=False):
                busy = gates.advance(self.project, self.contract, "api", kind="pre-review")
            result = gates.advance(self.project, self.contract, "api", kind="pre-review")
        self.assertEqual("running", busy["status"])
        self.assertNotIn("technical_retries_used", busy)
        self.assertEqual("uncertain", result["status"])
        self.assertIn("retirement history unavailable", result["reason"])
        self.assertTrue(result["reconciliation_required"])
        self.assertNotIn("technical_retries_used", result)
        self.assertEqual(1, worker.call_count)

    def test_pre_review_retry_budget_survives_resume(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        self.implemented("print('ok')")
        def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd), "stdin_sha256": None,
                      "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("pre-review failed before intent")
            return None
        args = (self.project, self.contract, "api")
        result, deadline = {"status": "running"}, time.monotonic() + 120
        with patch.object(gates.journal, "start_worker", side_effect=fail):
            while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
                result = gates.advance(*args, kind="pre-review")
                time.sleep(.02)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Pre-review technical retries exhausted", result["reason"])
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("blocked", gates.advance(*args, kind="pre-review")["status"])
        self.assertEqual("implemented", workflow.history(self.run / "api")[-1][2]["status"])

    def test_pre_review_retries_and_seals_prior_failed_launch(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        self.implemented("print('ok')")
        def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd), "stdin_sha256": None,
                      "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("pre-review failed before intent")
            return None
        args = (self.project, self.contract, "api")
        with patch.object(gates.journal, "start_worker", side_effect=fail):
            first = gates.advance(*args, kind="pre-review")
            recorded = gates.advance(*args, kind="pre-review")
        self.assertEqual("running", first["status"], first)
        self.assertEqual((1, 1), (recorded["technical_retries_used"], recorded["technical_retries_limit"]))
        deadline, result = time.monotonic() + 120, first
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = gates.advance(*args, kind="pre-review")
            time.sleep(.02)
        self.assertEqual("pre-review-passed", result["status"], result)
        self.assertEqual((1, 1), (result["technical_retries_used"], result["technical_retries_limit"]))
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
    return unittest.TestSuite([PreReviewPreintentRetryTests("test_busy_retirement_history_is_observed_without_a_new_worker"),
                               PreReviewPreintentRetryTests("test_retirement_with_unreadable_budget_requires_reconciliation"),
                               PreReviewPreintentRetryTests("test_pre_review_retries_and_seals_prior_failed_launch"),
                               PreReviewPreintentRetryTests("test_pre_review_retry_budget_survives_resume")])
