"""A checker pre-intent failure is reconciled before a new operation."""

import hashlib
import json
import time
import unittest
from unittest.mock import patch

from test_agent_assessment import AgentAssessmentTests, auto, workflow


class AgentPreintentRetryTests(AgentAssessmentTests):
    def test_checker_stops_after_the_configured_preintent_retry_budget(self):
        self.set_response([self.row()])
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        def fail(directory, identifier):
            task = json.loads((directory / (identifier + "-task.json")).read_text())
            launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                      "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                      "policy_contract": task["contract_path"]}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("failure before intent")
            return None
        deadline, result = time.monotonic() + 120, {"status": "running"}
        with patch.object(auto.phase.agent_operation, "start", side_effect=fail):
            while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
                result = auto.advance(*args, verify_models=False)
                time.sleep(.02)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Checker technical retries exhausted", result["reason"])
        self.assertEqual(3, result["technical_retries_used"])
        self.assertEqual(4, len(list((self.run / "operations").glob("auto-checker-*-phase-retry.json"))))
        self.assertEqual("gates-passed", workflow.history(self.run / "api")[-1][2]["status"])

    def test_checker_retries_failed_preintent_worker_and_verifies(self):
        self.set_response([self.row()])
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        with patch.object(auto.phase.agent_operation, "start", return_value=None):
            first = auto.advance(*args, verify_models=False)
        self.assertEqual("running", first["status"], first)
        identifier = first["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        diagnostic = operations / (identifier + "-worker-stderr")
        diagnostic.write_text("checker failed before intent")
        deadline, result = time.monotonic() + 120, first
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = auto.advance(*args, verify_models=False)
            time.sleep(.02)
        self.assertEqual("verified", result["status"], result)
        self.assertTrue(result["phase_id"].endswith("-retry-1"), result)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        marker, *_ = auto.preintent_retry.paths(self.contract, identifier)
        self.assertTrue(marker.is_file())
        with self.assertRaisesRegex(ValueError, "already been retired"):
            auto.journal.start_worker(operations, identifier, task["argv"], self.project, task["prompt"],
                                      locks=task["locks"], policy_contract=self.contract)
        with self.assertRaisesRegex(ValueError, "already been retired"):
            auto.journal.execute(operations, identifier, task["argv"], self.project, task["prompt"],
                                 locks=task["locks"], policy_contract=self.contract)
        diagnostic.write_text("changed")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([AgentPreintentRetryTests("test_checker_retries_failed_preintent_worker_and_verifies"),
                               AgentPreintentRetryTests("test_checker_stops_after_the_configured_preintent_retry_budget")])
