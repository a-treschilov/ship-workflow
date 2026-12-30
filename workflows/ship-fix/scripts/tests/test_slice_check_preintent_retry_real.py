"""Slice pre-review survives a worker failure before operation intent."""

import json
import time
import unittest
from unittest.mock import patch

from test_autonomous_slice_implementation import AutonomousSliceImplementationTests, auto, slice_checks, workflow


class SliceCheckPreintentRetryTests(AutonomousSliceImplementationTests):
    def test_busy_retirement_history_is_observed_without_a_new_worker(self):
        args, _ = self.prepare_run(check_code="print('passed')", technical_retries=1)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd), "stdin_sha256": None,
                      "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("failed before intent")
            return None
        original, calls = slice_checks.check_attempt, []
        def select(*args, **kwargs):
            calls.append(True)
            if len(calls) == 3:
                raise BlockingIOError("worker lock busy")
            return original(*args, **kwargs)
        with patch.object(slice_checks.journal, "start_worker", side_effect=fail) as worker, \
             patch.object(slice_checks, "check_attempt", side_effect=select):
            slice_checks.advance(self.project, self.contract, "api", "a")
            result = slice_checks.advance(self.project, self.contract, "api", "a")
        self.assertEqual("running", result["status"])
        self.assertNotIn("reconciliation_required", result)
        self.assertNotIn("technical_retries_used", result)
        self.assertEqual(1, worker.call_count)

    def test_concurrent_retirement_refreshes_reported_budget(self):
        args, _ = self.prepare_run(check_code="print('passed')", technical_retries=1)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd), "stdin_sha256": None,
                      "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("failed before intent")
            return None
        check_args = (self.project, self.contract, "api", "a")
        with patch.object(slice_checks.journal, "start_worker", side_effect=fail) as worker:
            first = slice_checks.advance(*check_args)
            with patch.object(slice_checks.preintent_retry, "record", return_value=False):
                busy = slice_checks.advance(*check_args)
            self.assertEqual("running", busy["status"])
            self.assertNotIn("technical_retries_used", busy)
            original, calls = slice_checks.check_attempt, []
            def select(contract, value, repo, slice_id, state_hash):
                result = original(contract, value, repo, slice_id, state_hash)
                if not calls:
                    calls.append(True)
                    slice_checks.preintent_retry.record(contract, value, repo, first["phase_id"], state_hash,
                                                        workflow=workflow, journal=slice_checks.journal, slice_id=slice_id)
                return result
            with patch.object(slice_checks, "check_attempt", side_effect=select):
                observed = slice_checks.advance(*check_args)
        self.assertEqual("running", observed["status"])
        self.assertEqual((1, 1), (observed["technical_retries_used"], observed["technical_retries_limit"]))
        self.assertEqual(1, worker.call_count)

    def test_slice_check_retry_budget_survives_resume(self):
        args, _ = self.prepare_run(check_code="print('passed')", technical_retries=1)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd), "stdin_sha256": None,
                      "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("slice check failed before intent")
            return None
        check_args = (self.project, self.contract, "api", "a")
        deadline, result = time.monotonic() + 120, {"status": "running"}
        with patch.object(slice_checks.journal, "start_worker", side_effect=fail):
            while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
                result = slice_checks.advance(*check_args)
                time.sleep(.02)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Slice check technical retries exhausted", result["reason"])
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("blocked", slice_checks.advance(*check_args)["status"])
        self.assertEqual("implemented", workflow.history(self.run / "api/slices/a")[-1][2]["status"])

    def test_slice_check_retry_is_sealed_and_detects_tampering(self):
        args, _ = self.prepare_run(check_code="print('passed')", technical_retries=1)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd), "stdin_sha256": None,
                      "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("slice check failed before intent")
            return None
        check_args = (self.project, self.contract, "api", "a")
        with patch.object(slice_checks.journal, "start_worker", side_effect=fail):
            first = slice_checks.advance(*check_args)
            recorded = slice_checks.advance(*check_args)
        self.assertEqual("running", first["status"], first)
        self.assertEqual((0, 1), (first["technical_retries_used"], first["technical_retries_limit"]))
        self.assertEqual((1, 1), (recorded["technical_retries_used"], recorded["technical_retries_limit"]))
        deadline, result = time.monotonic() + 120, first
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = slice_checks.advance(*check_args)
            time.sleep(.02)
        self.assertEqual("pre-review-passed", result["status"], result)
        self.assertEqual((1, 1), (result["technical_retries_used"], result["technical_retries_limit"]))
        self.assertTrue(result["phase_id"].endswith("-retry-1"), result)
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])
        operations = self.run / "operations"
        task = json.loads((operations / (first["phase_id"] + "-gate-task.json")).read_text())
        with self.assertRaisesRegex(ValueError, "already been retired"):
            slice_checks.journal.start_worker(operations, first["phase_id"], task["argv"], self.project,
                                              locks=task["locks"], policy_contract=self.contract)
        (operations / (first["phase_id"] + "-worker-stderr")).write_text("tampered")
        with self.assertRaises(ValueError):
            workflow.audit_slice_history(self.contract, "api", "a", strict=True)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceCheckPreintentRetryTests("test_busy_retirement_history_is_observed_without_a_new_worker"),
                               SliceCheckPreintentRetryTests("test_concurrent_retirement_refreshes_reported_budget"),
                               SliceCheckPreintentRetryTests("test_slice_check_retry_is_sealed_and_detects_tampering"),
                               SliceCheckPreintentRetryTests("test_slice_check_retry_budget_survives_resume")])
