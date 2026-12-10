"""A slice author should retry when its worker failed before recording intent."""

import hashlib
import json
import subprocess
import time
import unittest
from unittest.mock import patch

from test_autonomous_slice_implementation import AutonomousSliceImplementationTests, author_script, auto, workflow


class SliceAuthorPreintentTests(AutonomousSliceImplementationTests):
    def failed_launch(self, *, technical_retries=1):
        args, _ = self.prepare_run(technical_retries=technical_retries, complete_inventory=True, full_repair_policy=True)
        with patch.object(auto.phase.agent_operation, "start", return_value=None):
            first = auto.advance(*args)
        self.assertEqual("running", first["status"], first)
        identifier = first["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("slice worker failed before intent")
        return args, identifier

    def test_preintent_failure_retries_and_seals_history(self):
        args, identifier = self.failed_launch()
        result = self.run_step(auto, args)
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])
        diagnostic = self.run / "operations" / (identifier + "-worker-stderr")
        diagnostic.write_text("changed diagnostic")
        with self.assertRaises(ValueError):
            workflow.audit_slice_history(self.contract, "api", "a", strict=True)

    def test_user_source_change_prevents_retirement(self):
        args, identifier = self.failed_launch()
        user_file = self.repo / "a.txt"
        user_file.write_text("new user work\n")
        result = self.run_step(auto, args)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("new user work\n", user_file.read_text())
        self.assertFalse((self.run / "operations" / (identifier + "-slice-author-retired.json")).exists())

    def test_preintent_respects_retry_budget(self):
        args, identifier = self.failed_launch(technical_retries=0)
        result = self.run_step(auto, args)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Slice implementation technical retries exhausted", result["reason"])
        self.assertFalse(list((self.run / "operations").glob(identifier + "-retry-*-task.json")))

    def test_user_source_change_after_retirement_stops_retry(self):
        args, identifier = self.failed_launch()
        result = auto.advance(*args)
        self.assertEqual("running", result["status"], result)
        marker = self.run / "operations" / (identifier + "-slice-author-retired.json")
        self.assertTrue(marker.exists())
        user_file = self.repo / "a.txt"
        user_file.write_text("user work after retirement\n")
        with self.assertRaises(ValueError):
            auto.advance(*args)
        self.assertEqual("user work after retirement\n", user_file.read_text())

    def test_git_slice_retry_preserves_ignored_user_file(self):
        def git(*args):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        git("init", "-q")
        (self.repo / ".gitignore").write_text("user.log\n")
        git("add", "--", "a.txt", "b.txt", ".gitignore")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
        user_file = self.repo / "user.log"
        user_file.write_text("keep this work\n")
        args, _ = self.failed_launch()
        result = self.run_step(auto, args)
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual("keep this work\n", user_file.read_text())
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def test_preintent_then_partial_failure_retains_both_attempts(self):
        args, _ = self.failed_launch(technical_retries=2)
        marker = self.project / "failed-slice-author"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit","a.txt")\n'
                 ' (pathlib.Path(task["repo_path"])/"a.txt").write_text("partial\\n")\n'
                 ' for e in [{"type":"thread.started","thread_id":"first-author"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                 ' sys.exit(0)\n')
        self.executable.write_text(author_script().replace('call("begin-edit","a.txt")\n',
                                    first + 'call("begin-edit","a.txt")\n', 1))
        result = self.run_step(auto, args)
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(2, result["technical_retries_used"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def test_partial_failure_then_preintent_retains_both_attempts(self):
        args, _ = self.prepare_run(technical_retries=2, complete_inventory=True, full_repair_policy=True)
        marker = self.project / "failed-slice-author"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit","a.txt")\n'
                 ' (pathlib.Path(task["repo_path"])/"a.txt").write_text("partial\\n")\n'
                 ' for e in [{"type":"thread.started","thread_id":"first-author"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                 ' sys.exit(0)\n')
        self.executable.write_text(author_script().replace('call("begin-edit","a.txt")\n',
                                    first + 'call("begin-edit","a.txt")\n', 1))
        actual_start = auto.phase.agent_operation.start
        def intercept(*args, **kwargs):
            return None if "-retry-1" in args[1] else actual_start(*args, **kwargs)
        deadline = time.monotonic() + 180
        with patch.object(auto.phase.agent_operation, "start", side_effect=intercept):
            while time.monotonic() < deadline:
                result = auto.advance(*args)
                if "-retry-1" in result.get("phase_id", ""):
                    break
                self.assertEqual("running", result["status"], result)
                time.sleep(.05)
            else:
                self.fail("Slice retry did not start")
        identifier = result["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("slice retry failed before intent")
        result = self.run_step(auto, args)
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(2, result["technical_retries_used"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def test_retry_preserves_accepted_predecessor(self):
        args = self.prepare_second_slice()
        with patch.object(auto.phase.agent_operation, "start", return_value=None):
            first = auto.advance(*args)
        self.assertEqual("running", first["status"], first)
        identifier = first["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("dependent slice failed before intent")
        result = self.run_step(auto, args)
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual("a1\n", (self.repo / "a.txt").read_text())
        self.assertEqual("b1\n", (self.repo / "b.txt").read_text())
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "b", strict=True)["status"])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(SliceAuthorPreintentTests(name) for name in (
        "test_preintent_failure_retries_and_seals_history", "test_user_source_change_prevents_retirement",
        "test_preintent_respects_retry_budget", "test_git_slice_retry_preserves_ignored_user_file",
        "test_preintent_then_partial_failure_retains_both_attempts",
        "test_partial_failure_then_preintent_retains_both_attempts", "test_user_source_change_after_retirement_stops_retry",
        "test_retry_preserves_accepted_predecessor"))
