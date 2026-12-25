"""An unstarted slice review repair should be retried with its original author."""

import hashlib
import json
import subprocess
import time
import unittest
from unittest.mock import patch

from pathlib import Path
from test_autonomous_repair import repair_script
from test_autonomous_slice_implementation import AutonomousSliceImplementationTests, auto, slice_checks, slice_repair, slice_review, workflow


class SliceRepairPreintentTests(AutonomousSliceImplementationTests):
    def prepare_reviewed(self, technical_retries=1, git=False):
        if git:
            for command in (("init",), ("config", "user.name", "Workflow Test"),
                            ("config", "user.email", "workflow@example.invalid"), ("add", "."),
                            ("commit", "-m", "initial")):
                subprocess.run(["git", *command], cwd=self.repo, check=True, capture_output=True)
            self.initial_repo = self.cap(["a.txt", "b.txt"], "repo-initial-git.json")
            self.bases = {"a": self.cap(["a.txt"], "base-a-git.json"),
                          "b": self.cap(["b.txt"], "base-b-git.json")}
        args, reviewer_script = self.prepare_run(check_code="print('slice check passed')", technical_retries=technical_retries,
                                                 complete_inventory=git, full_repair_policy=git)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        self.assertEqual("pre-review-passed", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        finding = {"id": "api-1", "file": "a.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "wrong result", "verification_expectation": "verify result",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "empirical"}
        body = json.loads(Path(self.slice_review("a", ["a.txt"], 1, findings=[finding])).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        self.executable.write_text(reviewer_script)
        self.assertEqual("needs-fix", self.run_step(slice_review, args)["status"])
        self.executable.write_text(repair_script("author-a").replace("source.txt", "a.txt"))
        return args

    def failed_launch(self, technical_retries=1, git=False):
        args = self.prepare_reviewed(technical_retries, git=git)
        with patch.object(slice_repair.implementation.review, "ensure_models"), \
             patch.object(slice_repair.phase.agent_operation, "start", return_value=None):
            result = slice_repair.advance(*args)
        self.assertEqual("running", result["status"], result)
        identifier = result["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("slice review repair failed before intent")
        return args, identifier

    def test_slice_review_repair_recovers_before_intent(self):
        actual_start = slice_repair.phase.agent_operation.start
        def intercept(directory, identifier):
            if not identifier.startswith("auto-slice-repair-") or "-retry-" in identifier:
                return actual_start(directory, identifier)
            task = json.loads((directory / (identifier + "-task.json")).read_text())
            launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                      "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                      "policy_contract": task["contract_path"]}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("slice review repair failed before intent")
            return None
        with patch.object(slice_repair.phase.agent_operation, "start", side_effect=intercept):
            self.test_slice_repair_resumes_author_and_seals_finding_evidence()

    def test_changed_source_before_retirement_is_preserved(self):
        args, identifier = self.failed_launch()
        path = self.repo / "a.txt"
        path.write_text("user work\n")
        with patch.object(slice_repair.implementation.review, "ensure_models"):
            result = self.run_step(slice_repair, args)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("user work\n", path.read_text())
        self.assertFalse((self.run / "operations" / (identifier + "-slice-repair-retired.json")).exists())

    def test_technical_budget_exhaustion_does_not_dispatch_retry(self):
        args, identifier = self.failed_launch(technical_retries=0)
        with patch.object(slice_repair.implementation.review, "ensure_models"):
            result = self.run_step(slice_repair, args)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Slice repair technical retries exhausted", result["reason"])
        self.assertEqual(str(self.run / "operations" / (identifier + "-worker-stderr")), result["diagnostic_path"])
        self.assertEqual(str(self.run / "operations" / (identifier + "-slice-repair-retired.json")),
                         result["evidence_paths"]["retirement"])
        self.assertIn(result["diagnostic_path"], result["evidence_paths"]["supporting"])
        self.assertFalse(list((self.run / "operations").glob(identifier + "-retry-*-task.json")))

    def test_changed_source_after_retirement_prevents_dispatch(self):
        args, identifier = self.failed_launch()
        with patch.object(slice_repair.implementation.review, "ensure_models"):
            result = slice_repair.advance(*args)
            self.assertEqual("running", result["status"], result)
            self.assertTrue((self.run / "operations" / (identifier + "-slice-repair-retired.json")).exists())
            path = self.repo / "a.txt"
            path.write_text("new user work\n")
            with self.assertRaises(ValueError):
                slice_repair.advance(*args)
        self.assertEqual("new user work\n", path.read_text())

    def test_retired_diagnostic_is_sealed_in_slice_history(self):
        args, identifier = self.failed_launch()
        with patch.object(slice_repair.implementation.review, "ensure_models"):
            result = self.run_step(slice_repair, args)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])
        (self.run / "operations" / (identifier + "-worker-stderr")).write_text("tampered")
        with self.assertRaises(ValueError):
            workflow.audit_slice_history(self.contract, "api", "a", strict=True)

    def test_git_slice_repair_recovers_before_intent(self):
        args, _ = self.failed_launch(git=True)
        with patch.object(slice_repair.implementation.review, "ensure_models"):
            result = self.run_step(slice_repair, args)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual("fixed\n", (self.repo / "a.txt").read_text())
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def test_two_unstarted_slice_repairs_keep_the_full_lineage(self):
        args, first = self.failed_launch(technical_retries=2)
        actual_start = slice_repair.phase.agent_operation.start
        def intercept(directory, identifier):
            if identifier != first + "-retry-1":
                return actual_start(directory, identifier)
            task = json.loads((directory / (identifier + "-task.json")).read_text())
            launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                      "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                      "policy_contract": task["contract_path"]}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("second slice repair failed before intent")
            return None
        with patch.object(slice_repair.implementation.review, "ensure_models"), \
             patch.object(slice_repair.phase.agent_operation, "start", side_effect=intercept):
            result = self.run_step(slice_repair, args)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(2, result["technical_retries_used"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def test_preintent_then_partial_repair_preserves_both_attempts(self):
        args, _ = self.failed_launch(technical_retries=2)
        marker = self.project / "failed-slice-repair"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit", "a.txt")\n'
                 ' (pathlib.Path(task["repo_path"]) / "a.txt").write_text("partial\\n")\n'
                 ' for event in [{"type":"thread.started","thread_id":"author-a"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n')
        script = repair_script("author-a").replace("source.txt", "a.txt")
        self.executable.write_text(script.replace('call("begin-edit", "a.txt")\n', first + 'call("begin-edit", "a.txt")\n', 1))
        with patch.object(slice_repair.implementation.review, "ensure_models"):
            result = self.run_step(slice_repair, args)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(2, result["technical_retries_used"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def test_partial_repair_then_preintent_preserves_both_attempts(self):
        args = self.prepare_reviewed(technical_retries=2)
        marker = self.project / "failed-slice-repair"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit", "a.txt")\n'
                 ' (pathlib.Path(task["repo_path"]) / "a.txt").write_text("partial\\n")\n'
                 ' for event in [{"type":"thread.started","thread_id":"author-a"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n')
        script = repair_script("author-a").replace("source.txt", "a.txt")
        self.executable.write_text(script.replace('call("begin-edit", "a.txt")\n', first + 'call("begin-edit", "a.txt")\n', 1))
        actual_start = slice_repair.phase.agent_operation.start
        def intercept(*args, **kwargs):
            return None if "-retry-1" in args[1] else actual_start(*args, **kwargs)
        deadline = time.monotonic() + 180
        with patch.object(slice_repair.implementation.review, "ensure_models"), \
             patch.object(slice_repair.phase.agent_operation, "start", side_effect=intercept):
            while time.monotonic() < deadline:
                result = slice_repair.advance(*args)
                if "-retry-1" in result.get("phase_id", ""):
                    break
                self.assertEqual("running", result["status"], result)
                time.sleep(.05)
            else:
                self.fail("Slice repair retry did not start")
        identifier = result["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("slice repair retry failed before intent")
        with patch.object(slice_repair.implementation.review, "ensure_models"):
            result = self.run_step(slice_repair, args)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(2, result["technical_retries_used"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(SliceRepairPreintentTests(name) for name in (
        "test_slice_review_repair_recovers_before_intent", "test_changed_source_before_retirement_is_preserved",
        "test_technical_budget_exhaustion_does_not_dispatch_retry",
        "test_preintent_then_partial_repair_preserves_both_attempts",
        "test_partial_repair_then_preintent_preserves_both_attempts",
        "test_changed_source_after_retirement_prevents_dispatch", "test_retired_diagnostic_is_sealed_in_slice_history",
        "test_git_slice_repair_recovers_before_intent", "test_two_unstarted_slice_repairs_keep_the_full_lineage"))
