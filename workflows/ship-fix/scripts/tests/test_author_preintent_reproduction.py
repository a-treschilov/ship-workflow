"""Reproduce the initial-author worker failure before recorded intent."""

import hashlib
import json
import time
import unittest
from unittest.mock import patch

from test_autonomous_implementation import AutonomousImplementationTests, author_script, implementation, workflow


class AuthorPreintentReproductionTests(AutonomousImplementationTests):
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


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([AuthorPreintentReproductionTests("test_author_recovers_a_confirmed_preintent_failure"),
                               AuthorPreintentReproductionTests("test_unstarted_author_retirement_binds_task_and_original_source"),
                               AuthorPreintentReproductionTests("test_changed_user_source_is_not_replaced_or_retired"),
                               AuthorPreintentReproductionTests("test_preintent_failure_obeys_technical_retry_budget"),
                               AuthorPreintentReproductionTests("test_preintent_then_failed_author_preserves_both_attempts"),
                               AuthorPreintentReproductionTests("test_failed_author_then_preintent_preserves_both_attempts")])
