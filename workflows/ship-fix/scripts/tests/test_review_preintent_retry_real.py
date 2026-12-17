"""A reviewer worker can recover a confirmed pre-intent failure."""

import hashlib
import json
import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from test_agent_review import AgentReviewTests, autonomous_review, workflow


class ReviewPreintentRetryTests(AgentReviewTests):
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
    return unittest.TestSuite([ReviewPreintentRetryTests("test_reviewer_retry_is_sealed_and_rejects_diagnostic_tampering"),
                               ReviewPreintentRetryTests("test_exhausted_reviewer_reports_original_host_condition_without_retry")])
