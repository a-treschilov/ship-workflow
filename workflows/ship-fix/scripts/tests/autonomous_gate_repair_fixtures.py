"""Independent per-test setup for gate-repair lifecycle scenarios."""

import importlib.util
import json
import os
from pathlib import Path
import signal
import sys
import time
import unittest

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


class AutonomousGateRepairFixture(LifecycleFixture):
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


    def exercise_plan_gap_repair_is_bound_to_checker_and_charged_to_review_budget(self):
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


    def exercise_failed_pre_review_is_repaired_and_checked_again(self):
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
