"""Exercise bounded gate repairs through real lifecycle and artifact helpers."""

import importlib.util
import json
import os
from pathlib import Path
import signal
import sys
import time
import unittest
from unittest.mock import patch

from lifecycle_fixtures import LifecycleFixture
from lifecycle_context import workflow
from test_autonomous_implementation import author_script
from test_autonomous_repair import repair_script


HERE = Path(__file__).resolve().parents[2] / "lib"
spec = importlib.util.spec_from_file_location("test_autonomous_gate_repair", HERE / "autonomous_gate_repair.py")
gate_repair = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate_repair)


def gate_repair_script(agent_id):
    return '''#!{python}
import json, pathlib, subprocess, sys
prompt = sys.stdin.read()
bound = json.loads(prompt.splitlines()[1])
task_path = bound["task_path"]
task = json.loads(pathlib.Path(task_path).read_text())
evidence = pathlib.Path(task["evidence_dir"])
evidence.mkdir(parents=True, exist_ok=True)
helper = ".agents/workflows/ship-fix/scripts/ship_artifacts.py"
def call(*args):
    result = subprocess.run([sys.executable, "-I", "-B", helper, "--task", task_path, *args],
                            capture_output=True, text=True, check=True)
    return result.stdout.strip()
call("begin-edit", "source.txt")
(pathlib.Path(task["repo_path"]) / "source.txt").write_text("fixed\\n")
call("scope-check")
draft = evidence / "draft.json"
draft.write_text(json.dumps({{"task":"repair gate", "decisions":[], "invariants":[], "files":[],
    "pitfalls":[], "verify":[], "do_not_touch":[], "open_items":[]}}))
call("capsule-check", str(draft))
answer = json.dumps({{"status":"done", "capsule":str(draft)}})
for event in [{{"type":"thread.started", "thread_id":{agent!r}}},
              {{"type":"item.completed", "item":{{"type":"agent_message", "text":answer}}}},
              {{"type":"turn.completed", "usage":{{}}}}]: print(json.dumps(event))
'''.format(python=sys.executable, agent=agent_id)


class AutonomousGateRepairTests(LifecycleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.root, self.run = self.root.resolve(), self.run.resolve()
        self.contract = str(Path(self.contract).resolve())
        self.project = self.root / "project"
        (self.project / ".agents/workflows").mkdir(parents=True)
        (self.project / ".agents/workflows/ship-fix").symlink_to(HERE.parent, target_is_directory=True)
        (self.project / ".codex/agents").mkdir(parents=True)
        (self.project / ".codex/agents/implementer.toml").write_text(
            'name = "implementer"\ndeveloper_instructions = "Implement"\n')
        self.executable = self.project / "codex"
        self.executable.write_text(author_script())
        self.executable.chmod(0o755)
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 3, "deadline_seconds": 86400}
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_implementation_required": True,
                                      "agent_gate_repair_required": True, "agent_repair_required": True}
        self.c["author_rotation"] = "capsule"
        self.c["required_gates"]["api"][0].pop("command")
        self.c["required_gates"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c",
            "import pathlib; assert pathlib.Path('source.txt').read_text() == 'fixed\\n'"]
        self.save("contract.json", self.c)
        self.save("run.json", {"schema_version": 2, "run_id": self.run.name, "workflow": "fix", "repos": ["api"],
                               "started_at": "2026-01-01T00:00:00Z", "description": "Fix the original scenario"})

    def finish_step(self, module, **kwargs):
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        result = module.advance(*args, verify_models=False, **kwargs)
        deadline = time.monotonic() + 120
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            result = module.advance(*args, verify_models=False, **kwargs)
        return result

    def reviewed(self):
        self.ready()
        result = self.finish_step(gate_repair.implementation)
        self.assertEqual("implemented", result["status"], result)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.move("reviewed", review_path=self.review())

    def test_budget_output_accepts_only_the_known_cli_footer(self):
        self.assertEqual({"status": "valid"}, gate_repair.budget_output('{"status":"valid"}\nOK: review-budget\n'))
        with self.assertRaisesRegex(ValueError, "unexpected output"):
            gate_repair.budget_output('{"status":"valid"}\nextra')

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
        self.c["telemetry_policy"].update(agent_checker_required=True, agent_plan_gap_required=True)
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
            "implementation": "partial", "verification": "unverified", "reason": "behavior remains incorrect",
            "evidence_paths": []}]})
        events = [{"type": "thread.started", "thread_id": "checker-id"},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
                  {"type": "turn.completed", "usage": {}}]
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor e in '
                                   + repr(events) + ': print(json.dumps(e))\n')
        checker = gate_repair.load("autonomous_assessment")
        checked = self.finish_step(checker)
        self.assertEqual("blocked", checked["status"], checked)
        self.assertEqual(["fix.ac-1"], checked["criterion_ids"])
        self.executable.write_text(gate_repair_script("plan-gap-author"))
        result = self.finish_step(gate_repair, kind="plan-gap")
        self.assertEqual("edited-unverified", result["status"], result)
        current = workflow.history(self.run / "api")[-1][2]
        self.assertEqual((1, 0, "plan-gap-author"),
                         (current["review_fix_count"], current["gate_fix_count"], current["current_author_agent_id"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        output = self.run / "operations" / (checked["phase_id"] + "-stdout")
        output.write_bytes(output.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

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
        check = self.c["pre_review_checks"]["api"][0]
        check.pop("command")
        check["argv"] = [sys.executable, "-I", "-B", "-c",
                         "import pathlib; assert pathlib.Path('source.txt').read_text() == 'fixed\\n'"]
        self.save("contract.json", self.c)
        self.ready()
        self.assertEqual("implemented", self.finish_step(gate_repair.implementation)["status"])
        self.executable.write_text(gate_repair_script("pre-review-repair-id"))
        result = self.finish_step(gate_repair)
        self.assertEqual("edited-unverified", result["status"], result)
        state = workflow.history(self.run / "api")[-1][2]
        self.assertEqual(1, state["gate_fix_count"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        deadline = time.monotonic() + 60
        outcome = {"status": "running"}
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            outcome = gate_repair.gates.advance(self.project, self.contract, "api", kind="pre-review")
            time.sleep(.02)
        self.assertEqual("pre-review-passed", outcome["status"], outcome)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        plan = json.loads(Path(state["gate_repair_plan_path"]).read_text())
        output = self.run / "operations" / (plan["gate_phase_id"] + "-stdout")
        output.write_bytes(output.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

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
