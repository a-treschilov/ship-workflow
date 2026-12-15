"""A gate-repair author that never started should not strand the run."""

import hashlib
import json
import os
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from autonomous_gate_repair_fixtures import AutonomousGateRepairFixture, gate_repair, gate_repair_script, workflow


class GateRepairPreintentTests(AutonomousGateRepairFixture, unittest.TestCase):
    def failed_launch(self, *, technical_retries=3, resume=False):
        self.c["autonomy"]["technical_retries"] = technical_retries
        self.c["author_rotation"] = "resume" if resume else "capsule"
        self.save("contract.json", self.c)
        self.reviewed()
        self.executable.write_text(gate_repair_script("writer-id" if resume else "gate-repair-id"))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        deadline = time.monotonic() + 120
        with patch.object(gate_repair.phase.agent_operation, "start", return_value=None):
            while time.monotonic() < deadline:
                result = gate_repair.advance(*args, verify_models=False)
                if result.get("phase_id", "").startswith("auto-gate-repair-"):
                    break
                self.assertEqual("running", result["status"], result)
                time.sleep(.02)
            else:
                self.fail("Gate repair did not start")
        identifier = result["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("gate repair failed before intent")
        return identifier, args

    def test_preintent_failure_retries_without_new_gate_budget(self):
        identifier, _ = self.failed_launch()
        result = self.finish_step(gate_repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(1, workflow.history(self.run / "api")[-1][2]["gate_fix_count"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        (self.run / "operations" / (identifier + "-worker-stderr")).write_text("tampered")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_preintent_retry_rechecks_external_gate_input_before_dispatch(self):
        dependency = self.root / "gate-input.txt"
        dependency.write_text("initial\n")
        self.c["required_gates"]["api"][0]["input_paths"] = [str(dependency)]
        self.c["telemetry_policy"]["local_input_binding_required"] = True
        identifier, args = self.failed_launch()
        source_before = self.source.read_text()
        retry_id = identifier + "-retry-1"
        with patch.object(gate_repair.phase.agent_operation, "start", return_value=None):
            deadline = time.monotonic() + 120
            result = {"status": "running"}
            while result.get("phase_id") != retry_id and time.monotonic() < deadline:
                result = gate_repair.advance(*args, verify_models=False)
                if result.get("phase_id") != retry_id:
                    time.sleep(.02)
        self.assertEqual(retry_id, result["phase_id"], result)
        task_path = self.run / "operations" / (retry_id + "-task.json")
        task = gate_repair.phase.agent_operation.load_task(task_path.parent, retry_id, check_live_role=False)
        journal = gate_repair.journal
        descriptors = journal.acquire_repository_locks(task["locks"])
        try:
            with journal.open_directory(task_path.parent) as parent:
                run_process = journal.run_process

                def mutate_after_intent(*worker_args, **worker_kwargs):
                    if worker_args[8] == retry_id:
                        self.assertTrue((task_path.parent / (retry_id + "-intent.json")).exists())
                        dependency.write_text("changed after retry preparation\n")
                    return run_process(*worker_args, **worker_kwargs)

                with patch.object(journal, "run_process", side_effect=mutate_after_intent):
                    retry = journal._execute_locked(parent, retry_id, task["argv"], Path(task["cwd"]),
                        task["prompt"], task["locks"], descriptors, self.contract, None)
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
        self.assertEqual("finished", retry["status"])
        self.assertTrue((task_path.parent / (retry_id + "-intent.json")).exists())
        self.assertIsNone(retry["result"]["exit_code"])
        self.assertIn("Check input changed during execution", retry["result"]["error"])
        self.assertEqual("changed after retry preparation\n", dependency.read_text())
        self.assertEqual(source_before, self.source.read_text())
        self.assertEqual("reviewed", workflow.history(self.run / "api")[-1][2]["status"])

    def test_retry_resumes_original_author(self):
        self.failed_launch(resume=True)
        result = self.finish_step(gate_repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual("writer-id", workflow.history(self.run / "api")[-1][2]["current_author_agent_id"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_changed_source_before_retirement_is_preserved(self):
        identifier, _ = self.failed_launch()
        self.source.write_text("new user work\n")
        result = self.finish_step(gate_repair)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("new user work\n", self.source.read_text())
        self.assertFalse((self.run / "operations" / (identifier + "-gate-author-retired.json")).exists())

    def test_changed_source_after_retirement_cannot_dispatch(self):
        identifier, args = self.failed_launch()
        result = gate_repair.advance(*args, verify_models=False)
        self.assertEqual("running", result["status"], result)
        self.assertTrue((self.run / "operations" / (identifier + "-gate-author-retired.json")).exists())
        self.source.write_text("new user work\n")
        with self.assertRaises(ValueError):
            gate_repair.advance(*args, verify_models=False)
        self.assertEqual("new user work\n", self.source.read_text())

    def test_preintent_failure_obeys_technical_budget(self):
        identifier, _ = self.failed_launch(technical_retries=0)
        result = self.finish_step(gate_repair)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Gate author technical retries exhausted", result["reason"])
        self.assertFalse(list((self.run / "operations").glob(identifier + "-retry-*-task.json")))

    def test_missing_retirement_boundary_does_not_restart_earlier_author(self):
        identifier, args = self.failed_launch()
        self.assertEqual("running", gate_repair.advance(*args, verify_models=False)["status"])
        operations = self.run / "operations"
        (operations / (identifier + "-retry-1-task.json")).write_text("{}")
        (operations / (identifier + "-gate-author-retired.json")).unlink()
        with self.assertRaisesRegex(ValueError, "missing earlier boundary"):
            gate_repair.advance(*args, verify_models=False)

    def test_two_unstarted_attempts_preserve_the_entire_lineage(self):
        first, _ = self.failed_launch(technical_retries=2)
        actual_start = gate_repair.phase.agent_operation.start
        def intercept(directory, identifier):
            if identifier != first + "-retry-1":
                return actual_start(directory, identifier)
            task = json.loads((directory / (identifier + "-task.json")).read_text())
            launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                      "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                      "policy_contract": task["contract_path"]}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("second worker failed before intent")
            return None
        with patch.object(gate_repair.phase.agent_operation, "start", side_effect=intercept):
            result = self.finish_step(gate_repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(1, workflow.history(self.run / "api")[-1][2]["gate_fix_count"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        (self.run / "operations" / (first + "-worker-stderr")).write_text("changed")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_plan_gap_author_retries_before_intent(self):
        actual_start = gate_repair.phase.agent_operation.start
        advance_gate = gate_repair.gates.advance
        def wait_for_gate(*args, **kwargs):
            deadline = time.monotonic() + 600
            result = advance_gate(*args, **kwargs)
            while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
                time.sleep(.1)
                result = advance_gate(*args, **kwargs)
            return result
        def intercept(directory, identifier):
            if not identifier.startswith("auto-plan-gap-") or "-retry-" in identifier:
                return actual_start(directory, identifier)
            task = json.loads((directory / (identifier + "-task.json")).read_text())
            launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                      "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                      "policy_contract": task["contract_path"]}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("plan gap worker failed before intent")
            return None
        with patch.object(gate_repair.phase.agent_operation, "start", side_effect=intercept), \
             patch.object(gate_repair.gates, "advance", side_effect=wait_for_gate):
            self.exercise_plan_gap_repair_is_bound_to_checker_and_charged_to_review_budget()

    def test_pre_review_author_retries_before_intent_and_rechecks(self):
        actual_start = gate_repair.phase.agent_operation.start
        def intercept(directory, identifier):
            if not identifier.startswith("auto-gate-repair-") or "-retry-" in identifier:
                return actual_start(directory, identifier)
            task = json.loads((directory / (identifier + "-task.json")).read_text())
            launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                      "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                      "policy_contract": task["contract_path"]}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("pre-review repair failed before intent")
            return None
        with patch.object(gate_repair.phase.agent_operation, "start", side_effect=intercept):
            self.exercise_failed_pre_review_is_repaired_and_checked_again()


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(GateRepairPreintentTests(name) for name in (
        "test_preintent_failure_retries_without_new_gate_budget", "test_retry_resumes_original_author",
        "test_changed_source_before_retirement_is_preserved", "test_changed_source_after_retirement_cannot_dispatch",
        "test_preintent_failure_obeys_technical_budget", "test_plan_gap_author_retries_before_intent",
        "test_missing_retirement_boundary_does_not_restart_earlier_author",
        "test_two_unstarted_attempts_preserve_the_entire_lineage",
        "test_pre_review_author_retries_before_intent_and_rechecks"))
