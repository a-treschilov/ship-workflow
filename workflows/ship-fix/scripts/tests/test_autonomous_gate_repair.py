"""Exercise bounded gate repairs through real lifecycle and artifact helpers."""

import json
import os
from pathlib import Path
import signal
import sys
import time
import unittest
from unittest.mock import patch

from autonomous_gate_repair_fixtures import (
    AutonomousGateRepairFixture, gate_repair, gate_repair_script, repair_script, workflow,
)


class AutonomousGateRepairTests(AutonomousGateRepairFixture, unittest.TestCase):
    def test_gate_author_rechecks_failure_input_before_dispatch(self):
        dependency = self.root / "gate-input.txt"
        dependency.write_text("initial\n")
        self.c["required_gates"]["api"][0]["input_paths"] = [str(dependency)]
        self.c["telemetry_policy"]["local_input_binding_required"] = True
        self.save("contract.json", self.c)
        self.reviewed()
        self.executable.write_text(gate_repair_script("repair-id"))
        task_path, deadline = None, time.monotonic() + 90
        with patch.object(gate_repair.phase.agent_operation, "start", return_value=None):
            while time.monotonic() < deadline:
                result = gate_repair.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                             verify_models=False)
                tasks = list((self.run / "operations").glob("auto-gate-repair-*-task.json"))
                if tasks:
                    task_path = tasks[0]
                    break
                self.assertIn(result["status"], {"running", "uncertain"}, result)
                time.sleep(.05)
        self.assertIsNotNone(task_path, "Gate author task was not prepared")
        task = gate_repair.phase.agent_operation.load_task(task_path.parent, task_path.name.removesuffix("-task.json"),
                                                          check_live_role=False)
        gate_repair.phase.agent_operation.verify_repair_source(task)
        dependency.write_text("changed\n")
        with self.assertRaises(ValueError):
            gate_repair.phase.agent_operation.verify_repair_source(task)
        self.assertEqual("reviewed", workflow.history(self.run / "api")[-1][2]["status"])

    def test_explicit_gate_repair_blocker_reason_is_preserved_without_retry(self):
        self.reviewed()
        answer = json.dumps({"status": "blocked", "reason": "Missing gate dependency"})
        events = [{"type": "thread.started", "thread_id": "repair-id"},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
                  {"type": "turn.completed", "usage": {}}]
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor e in '
                                   + repr(events) + ': print(json.dumps(e))\n')
        result = self.finish_step(gate_repair)
        self.assertEqual(("blocked", "Missing gate dependency"), (result["status"], result["reason"]))
        self.assertEqual("reviewed", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-gate-repair-*-task.json"))))


    def test_plan_gap_repair_is_bound_to_checker_and_charged_to_review_budget(self):
        self.exercise_plan_gap_repair_is_bound_to_checker_and_charged_to_review_budget()

    def test_exhausted_plan_gap_budget_prevents_author_dispatch(self):
        self.c["telemetry_policy"].update(agent_checker_required=True, agent_plan_gap_required=True)
        self.c["autonomy"]["review_fix_limit"] = 0
        self.c["required_gates"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('passed')"]
        self.save("contract.json", self.c)
        (self.project / ".codex/agents/plan-checker.toml").write_text(
            'name = "plan-checker"\ndeveloper_instructions = "Assess independently"\n')
        self.reviewed()
        deadline = time.monotonic() + 40
        gate = {"status": "running"}
        while gate["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            gate = gate_repair.gates.advance(self.project, self.contract, "api")
            time.sleep(.02)
        self.assertEqual("gates-passed", gate["status"], gate)
        answer = json.dumps({"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1",
            "implementation": "unmet", "verification": "unverified", "reason": "behavior absent", "evidence_paths": []}]})
        events = [{"type": "thread.started", "thread_id": "checker-id"},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
                  {"type": "turn.completed", "usage": {}}]
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor e in '
                                   + repr(events) + ': print(json.dumps(e))\n')
        checker = gate_repair.load("autonomous_assessment")
        self.assertEqual("blocked", self.finish_step(checker)["status"])
        self.executable.write_text(gate_repair_script("must-not-dispatch"))
        result = self.finish_step(gate_repair, kind="plan-gap")
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Plan-gap repair budget exhausted", result["reason"])
        self.assertFalse(list((self.run / "operations").glob("auto-plan-gap-*-task.json")))


    def test_gate_repair_resumes_after_checkpoint_publication(self):
        self.reviewed()
        self.executable.write_text(gate_repair_script("gate-repair-id"))
        publish = gate_repair.implementation.publish_once

        def interrupt(contract, destination, value, **kwargs):
            result = publish(contract, destination, value, **kwargs)
            if destination.name == "checkpoint.json":
                raise TypeError("controller interrupted after checkpoint")
            return result

        with patch.object(gate_repair.implementation, "publish_once", side_effect=interrupt):
            with self.assertRaisesRegex(TypeError, "controller interrupted"):
                self.finish_step(gate_repair)
        tasks = list((self.run / "operations").glob("auto-gate-repair-*-task.json"))
        self.assertEqual(1, len(tasks))
        identifier = tasks[0].name.removesuffix("-task.json")
        self.assertFalse((self.run / "telemetry" / (identifier + "-end.json")).exists())
        checkpoint = self.run / "api/author" / identifier / "checkpoint.json"
        saved = checkpoint.read_bytes()
        result = self.finish_step(gate_repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(identifier, result["phase_id"])
        self.assertEqual(saved, checkpoint.read_bytes())
        self.assertEqual(1, workflow.history(self.run / "api")[-1][2]["gate_fix_count"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_missing_gate_repair_handoff_file_is_blocked(self):
        self.reviewed()
        script = gate_repair_script("gate-repair-id").replace('answer = json.dumps(', 'draft.unlink()\nanswer = json.dumps(', 1)
        self.executable.write_text(script)
        result = self.finish_step(gate_repair)
        self.assertEqual("blocked", result["status"], result)
        end = self.run / "telemetry" / (result["phase_id"] + "-end.json")
        self.assertEqual("blocked", json.loads(end.read_text())["status"])

    def test_failed_gate_is_repaired_and_charged_to_gate_budget(self):
        self.reviewed()
        self.executable.write_text(gate_repair_script("gate-repair-id"))
        result = self.finish_step(gate_repair)
        self.assertEqual("edited-unverified", result["status"], result)
        current = workflow.history(self.run / "api")[-1][2]
        self.assertEqual((1, 0, "gate-repair-id"),
                         (current["gate_fix_count"], current["review_fix_count"], current["current_author_agent_id"]))
        self.assertEqual("failed", json.loads(Path(result["gate_failure_paths"][0]).read_text())["status"])
        self.assertEqual("fixed\n", self.source.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        output = self.run / "operations" / (result["phase_id"] + "-stdout")
        output.write_bytes(output.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")


    def test_exhausted_gate_budget_prevents_author_dispatch(self):
        self.c["autonomy"]["gate_fix_limit"] = 0
        self.save("contract.json", self.c)
        self.reviewed()
        self.executable.write_text(gate_repair_script("gate-repair-id"))
        result = self.finish_step(gate_repair)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Gate-fix budget exhausted", result["reason"])
        self.assertFalse(list((self.run / "operations").glob("auto-gate-repair-*-task.json")))
        self.assertFalse(list((self.run / "telemetry").glob("auto-gate-repair-*-start.json")))


    def test_gate_repair_audits_failure_with_path_like_check_id(self):
        self.c["required_gates"]["api"][0]["id"] = "../unsafe-check"
        self.save("contract.json", self.c)
        self.reviewed()
        self.executable.write_text(gate_repair_script("gate-repair-id"))
        result = self.finish_step(gate_repair)
        self.assertEqual("edited-unverified", result["status"], result)
        failure = Path(result["gate_failure_paths"][0])
        self.assertTrue(failure.is_relative_to(self.run / "gates"))
        self.assertEqual("../unsafe-check", json.loads(failure.read_text())["criterion_id"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])


    def test_failed_pre_review_is_repaired_and_checked_again(self):
        self.exercise_failed_pre_review_is_repaired_and_checked_again()

    def test_pre_review_repair_does_not_dispatch_when_gate_budget_is_exhausted(self):
        self.c["autonomy"]["gate_fix_limit"] = 0
        check = self.c["pre_review_checks"]["api"][0]
        check.pop("command")
        check["argv"] = [sys.executable, "-I", "-B", "-c", "raise SystemExit(2)"]
        self.save("contract.json", self.c)
        self.ready()
        self.assertEqual("implemented", self.finish_step(gate_repair.implementation)["status"])
        result = self.finish_step(gate_repair)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Gate-fix budget exhausted", result["reason"])
        self.assertFalse(list((self.run / "operations").glob("auto-gate-repair-*-task.json")))


    def test_repeated_pre_review_repairs_use_current_capsule_and_budget(self):
        check = self.c["pre_review_checks"]["api"][0]
        check.pop("command")
        check["argv"] = [sys.executable, "-I", "-B", "-c",
                         "import pathlib; assert pathlib.Path('source.txt').read_text() == 'fixed\\n'"]
        self.save("contract.json", self.c)
        self.ready()
        self.assertEqual("implemented", self.finish_step(gate_repair.implementation)["status"])
        self.executable.write_text(gate_repair_script("first-repair-id").replace("fixed\\n", "partial\\n"))
        first = self.finish_step(gate_repair)
        self.assertEqual("edited-unverified", first["status"], first)
        self.executable.write_text(gate_repair_script("second-repair-id"))
        second = self.finish_step(gate_repair)
        self.assertEqual("edited-unverified", second["status"], second)
        current = workflow.history(self.run / "api")[-1][2]
        self.assertEqual(2, current["gate_fix_count"])
        self.assertEqual(first["capsule_path"], current["capsule_handoff"]["capsule_path"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])


    def test_pre_review_repair_recovers_after_check_worker_loss(self):
        marker, release, counter = (self.project / name for name in ("early-started", "early-release", "early-count"))
        self.addCleanup(release.touch)
        code = ("import pathlib,time; marker=pathlib.Path(" + repr(str(marker)) + "); "
                "release=pathlib.Path(" + repr(str(release)) + "); counter=pathlib.Path(" + repr(str(counter)) + "); "
                "counter.write_text(counter.read_text()+'x' if counter.exists() else 'x'); marker.touch(); "
                "exec('while not release.exists():\\n time.sleep(.02)'); raise SystemExit(4)")
        check = self.c["pre_review_checks"]["api"][0]
        check.pop("command")
        check["argv"] = [sys.executable, "-I", "-B", "-c", code]
        self.save("contract.json", self.c)
        self.ready()
        self.assertEqual("implemented", self.finish_step(gate_repair.implementation)["status"])
        self.executable.write_text(gate_repair_script("recovered-repair-id"))
        started = gate_repair.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
        deadline = time.monotonic() + 30
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(marker.exists())
        os.kill(started["worker_pid"], signal.SIGKILL)
        release.touch()
        result = self.finish_step(gate_repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual("x", counter.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])


    def test_all_failed_gates_are_bound_to_one_repair(self):
        other = dict(self.c["required_gates"]["api"][0])
        other["id"] = "gate.other"
        self.c["required_gates"]["api"].append(other)
        self.save("contract.json", self.c)
        self.reviewed()
        self.executable.write_text(gate_repair_script("gate-repair-id"))
        result = self.finish_step(gate_repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(2, len(result["gate_failure_paths"]))
        state = workflow.history(self.run / "api")[-1][2]
        self.assertEqual(1, state["gate_fix_count"])
        self.assertTrue(all(path in state["artifact_hashes"] for path in result["gate_failure_paths"]))
        plan = json.loads(Path(state["gate_repair_plan_path"]).read_text())
        self.assertEqual(["gate.other", "gate.tests"], [item["id"] for item in plan["failures"]])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])


    def test_resume_policy_uses_the_original_author_session(self):
        self.c["author_rotation"] = "resume"
        self.save("contract.json", self.c)
        self.reviewed()
        self.executable.write_text(gate_repair_script("writer-id"))
        result = self.finish_step(gate_repair)
        self.assertEqual("edited-unverified", result["status"], result)
        current = workflow.history(self.run / "api")[-1][2]
        self.assertFalse(current.get("capsule_handoff"))
        task = json.loads((self.run / "operations" / (result["phase_id"] + "-task.json")).read_text())
        self.assertEqual("writer-id", task["argv"][task["argv"].index("resume") + 1])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])


    def test_following_review_repair_uses_the_gate_repair_authors_capsule(self):
        self.reviewed()
        self.executable.write_text(gate_repair_script("gate-repair-id"))
        first = self.finish_step(gate_repair)
        self.assertEqual("edited-unverified", first["status"], first)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "null returns wrong result", "verification_expectation": "verify result",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "empirical"}
        self.move("needs-fix", review_path=self.review([finding]))
        self.executable.write_text(repair_script("review-repair-id").replace('write_text("fixed\\n")', 'write_text("fixed2\\n")'))
        result = self.finish_step(gate_repair.repair)
        self.assertEqual("edited-unverified", result["status"], result)
        current = workflow.history(self.run / "api")[-1][2]
        self.assertEqual(first["capsule_path"], current["capsule_handoff"]["capsule_path"])
        self.assertEqual((1, 1, "review-repair-id"),
                         (current["gate_fix_count"], current["review_fix_count"], current["current_author_agent_id"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])


    def test_completed_gate_repair_response_survives_worker_loss(self):
        self.reviewed()
        marker, release = self.project / "gate-repair-started", self.project / "gate-repair-release"
        self.addCleanup(release.touch)
        code = gate_repair_script("gate-repair-id").replace('answer = json.dumps(',
            'import os,time\nmarker=pathlib.Path(' + repr(str(marker)) + ')\n'
            'release=pathlib.Path(' + repr(str(release)) + ')\nmarker.write_text(str(os.getppid()))\n'
            'while not release.exists(): time.sleep(.02)\nanswer = json.dumps(')
        self.executable.write_text(code)
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        result = gate_repair.advance(*args, verify_models=False)
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if marker.exists():
                break
            time.sleep(.02)
            result = gate_repair.advance(*args, verify_models=False)
        self.assertTrue(marker.exists())
        worker_pid = int(marker.read_text())
        self.assertGreater(worker_pid, 1)
        self.assertNotEqual(os.getpid(), worker_pid)
        os.kill(worker_pid, signal.SIGKILL)
        release.touch()
        deadline = time.monotonic() + 90
        result = {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            result = gate_repair.advance(*args, verify_models=False)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-gate-repair-*-task.json"))))
        end = json.loads((self.run / "telemetry" / (result["phase_id"] + "-end.json")).read_text())
        self.assertTrue(any(name.endswith("-process-end.json") for name in end["agent_operation_artifact_hashes"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])


if __name__ == "__main__":
    unittest.main()
