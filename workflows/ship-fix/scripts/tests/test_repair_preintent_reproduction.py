"""A review repair worker that never started should be retried safely."""

import hashlib
import json
import time
import unittest
from unittest.mock import patch

from test_autonomous_repair import AutonomousRepairTests, repair, repair_script, workflow


class RepairPreintentTests(AutonomousRepairTests):
    def failed_launch(self, *, resume=False, technical_retries=3):
        self.c["author_rotation"] = "resume" if resume else "capsule"
        self.c["autonomy"]["technical_retries"] = technical_retries
        self.save("contract.json", self.c)
        self.needs_fix()
        self.executable.write_text(repair_script("writer-id" if resume else "repair-id"))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        with patch.object(repair.phase.agent_operation, "start", return_value=None):
            first = repair.advance(*args, verify_models=False)
        self.assertEqual("running", first["status"], first)
        identifier = first["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("repair worker failed before intent")
        return identifier

    def test_preintent_failure_retries_same_repair_and_seals_history(self):
        identifier = self.failed_launch()
        result = self.finish_step(repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("fixed\n", self.source.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        (self.run / "operations" / (identifier + "-worker-stderr")).write_text("tampered")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_preintent_retry_resumes_original_author_session(self):
        self.failed_launch(resume=True)
        result = self.finish_step(repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual("writer-id", workflow.history(self.run / "api")[-1][2]["current_author_agent_id"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_changed_source_is_preserved_and_not_retired(self):
        identifier = self.failed_launch()
        self.source.write_text("user work\n")
        result = self.finish_step(repair)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("user work\n", self.source.read_text())
        self.assertFalse((self.run / "operations" / (identifier + "-repair-retired.json")).exists())

    def test_preintent_respects_retry_budget(self):
        identifier = self.failed_launch(technical_retries=0)
        result = self.finish_step(repair)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Review repair technical retries exhausted", result["reason"])
        self.assertEqual(str(self.run / "operations" / (identifier + "-worker-stderr")), result["diagnostic_path"])
        self.assertEqual(str(self.run / "operations" / (identifier + "-repair-retired.json")),
                         result["evidence_paths"]["retirement"])
        self.assertIn(result["diagnostic_path"], result["evidence_paths"]["supporting"])
        self.assertFalse(list((self.run / "operations").glob(identifier + "-retry-*-task.json")))

    def test_source_changed_after_retirement_prevents_retry(self):
        identifier = self.failed_launch()
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        result = repair.advance(*args, verify_models=False)
        self.assertEqual("running", result["status"], result)
        self.assertTrue((self.run / "operations" / (identifier + "-repair-retired.json")).exists())
        self.source.write_text("new user work\n")
        with self.assertRaises(ValueError):
            repair.advance(*args, verify_models=False)
        self.assertEqual("new user work\n", self.source.read_text())

    def test_preintent_then_partial_repair_preserves_attempts(self):
        self.failed_launch()
        marker = self.project / "failed-repair-author"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit", "source.txt")\n'
                 ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                 ' for event in [{"type":"thread.started","thread_id":"first-repair"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n')
        self.executable.write_text(repair_script("repair-id").replace('call("begin-edit", "source.txt")\n',
                                   first + 'call("begin-edit", "source.txt")\n', 1))
        result = self.finish_step(repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(2, result["technical_retries_used"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_partial_repair_then_preintent_preserves_attempts(self):
        self.needs_fix()
        marker = self.project / "failed-repair-author"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit", "source.txt")\n'
                 ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                 ' for event in [{"type":"thread.started","thread_id":"first-repair"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n')
        self.executable.write_text(repair_script("repair-id").replace('call("begin-edit", "source.txt")\n',
                                   first + 'call("begin-edit", "source.txt")\n', 1))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        actual_start = repair.phase.agent_operation.start
        def intercept(*args, **kwargs):
            return None if "-retry-1" in args[1] else actual_start(*args, **kwargs)
        deadline = time.monotonic() + 120
        with patch.object(repair.phase.agent_operation, "start", side_effect=intercept):
            while time.monotonic() < deadline:
                result = repair.advance(*args, verify_models=False)
                if "-retry-1" in result.get("phase_id", ""):
                    break
                self.assertEqual("running", result["status"], result)
                time.sleep(.02)
            else:
                self.fail("Repair retry did not start")
        identifier = result["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("repair retry failed before intent")
        result = self.finish_step(repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(2, result["technical_retries_used"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(RepairPreintentTests(name) for name in (
        "test_preintent_failure_retries_same_repair_and_seals_history",
        "test_preintent_retry_resumes_original_author_session", "test_changed_source_is_preserved_and_not_retired",
        "test_preintent_respects_retry_budget", "test_preintent_then_partial_repair_preserves_attempts",
        "test_partial_repair_then_preintent_preserves_attempts", "test_source_changed_after_retirement_prevents_retry"))
