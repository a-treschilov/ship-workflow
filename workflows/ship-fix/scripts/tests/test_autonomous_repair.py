"""Exercise bounded review repair through real lifecycle and artifact helpers."""

import fcntl
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from lifecycle_fixtures import LifecycleFixture
from lifecycle_context import workflow
from test_autonomous_implementation import author_script


HERE = Path(__file__).resolve().parents[2] / "lib"
spec = importlib.util.spec_from_file_location("test_autonomous_repair", HERE / "autonomous_repair.py")
repair = importlib.util.module_from_spec(spec)
spec.loader.exec_module(repair)


def repair_script(agent_id):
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
call("run", "finding-proof", "--", sys.executable, "-c", "print('verified')")
call("record", "finding-proof", "--claim", "api-1=The original case is fixed", "--environment", "fixture",
     "--data-scope", "original case")
applied_input = evidence / "applied-input.json"
applied_input.write_text(json.dumps({{"applied":[{{"id":"api-1", "verified":"checked", "runs":["finding-proof"]}}],
                                     "failed":[], "skipped":[]}}))
applied = call("applied", str(applied_input)).split("applied: ", 1)[1]
draft = evidence / "draft.json"
draft.write_text(json.dumps({{"task":"repair", "decisions":[], "invariants":[], "files":[],
    "pitfalls":[], "verify":[], "do_not_touch":[], "open_items":[]}}))
call("capsule-check", str(draft))
answer = json.dumps({{"status":"done", "applied":applied, "capsule":str(draft)}})
for event in [{{"type":"thread.started", "thread_id":{agent!r}}},
              {{"type":"item.completed", "item":{{"type":"agent_message", "text":answer}}}},
              {{"type":"turn.completed", "usage":{{}}}}]: print(json.dumps(event))
'''.format(python=sys.executable, agent=agent_id)


class AutonomousRepairTests(LifecycleFixture, unittest.TestCase):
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
                                      "agent_repair_required": True}
        self.c["author_rotation"] = "capsule"
        self.save("contract.json", self.c)
        self.save("run.json", {"schema_version": 2, "run_id": self.run.name, "workflow": "fix", "repos": ["api"],
                               "started_at": "2026-01-01T00:00:00Z", "description": "Fix the original scenario"})

    def test_review_repair_precheck_rejects_replaced_controller_contract(self):
        contract = Path(self.contract)
        expected = workflow.sha(contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        output = self.run / "repair-plan.json"
        real_run = subprocess.run
        def replace_before_child(*args, **kwargs):
            contract.write_bytes(contract.read_bytes() + b" ")
            return real_run(*args, **kwargs)
        with repair.runtime.state.controller_binding.scope(contract, policy, expected), \
             patch.object(repair.subprocess, "run", side_effect=replace_before_child):
            with self.assertRaisesRegex(ValueError, "Helper contract changed"):
                repair.prepare_plan(self.project, contract, self.c, "api", self.run / "state.json", {}, output, None)
        self.assertFalse(output.exists())

    def finish_step(self, module):
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        result = module.advance(*args, verify_models=False)
        deadline = time.monotonic() + 90
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            result = module.advance(*args, verify_models=False)
        return result

    def needs_fix(self):
        self.ready()
        result = self.finish_step(repair.implementation)
        self.assertEqual("implemented", result["status"], result)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "null returns wrong result", "verification_expectation": "verify result",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "empirical"}
        self.move("needs-fix", review_path=self.review([finding]))


    def test_explicit_repair_blocker_reason_is_preserved_without_retry(self):
        self.needs_fix()
        answer = json.dumps({"status": "blocked", "reason": "Missing repair dependency"})
        events = [{"type": "thread.started", "thread_id": "repair-id"},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
                  {"type": "turn.completed", "usage": {}}]
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor e in '
                                   + repr(events) + ': print(json.dumps(e))\n')
        result = self.finish_step(repair)
        self.assertEqual(("blocked", "Missing repair dependency"), (result["status"], result["reason"]))
        self.assertEqual("needs-fix", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-repair-*-task.json"))))

    def test_capsule_rotation_records_repair_and_preserves_auditable_proof(self):
        self.needs_fix()
        self.executable.write_text(repair_script("repair-id"))
        result = self.finish_step(repair)
        self.assertEqual("edited-unverified", result["status"], result)
        current = workflow.history(self.run / "api")[-1][2]
        self.assertEqual((1, "repair-id"), (current["review_fix_count"], current["current_author_agent_id"]))
        self.assertEqual("fixed\n", self.source.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        state_path = workflow.history(self.run / "api")[-1][1]
        original_state = state_path.read_bytes()
        forged = dict(current)
        forged.pop("repair_task_path")
        state_path.write_text(json.dumps(forged))
        with self.assertRaisesRegex(ValueError, "lacks its required agent operation"):
            workflow.validate_history(self.contract, "api")
        state_path.write_bytes(original_state)
        output = self.run / "operations" / (result["phase_id"] + "-stdout")
        value = workflow.with_read_policy(workflow.contract(self.contract), ((str(self.run),
                    ("operations/" + result["phase_id"] + "-stdout",)),))
        events = workflow.history(self.run / "api", value)
        with patch.object(workflow.agent_repair_proof_module.agent, "load_task",
                          side_effect=AssertionError("Excluded operation was accessed")):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.agent_repair_proof(self.contract, value, "api", events[-2][1], events[-2][2], events[-1][2],
                                            workflow.event_manifest(value, "api", events[-1][2]))
        output.write_bytes(output.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_partial_review_repair_retries_and_still_requires_fresh_finding_proof(self):
        self.needs_fix()
        marker = self.project / "first-repair-attempt"
        inherited = self.project / "retry-inherited"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit", "source.txt")\n'
                 ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                 ' for event in [{"type":"thread.started","thread_id":"first-repair"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n'
                 'assert (pathlib.Path(task["repo_path"]) / "source.txt").read_text() == "partial\\n"\n'
                 'pathlib.Path(' + repr(str(inherited)) + ').touch()\n')
        script = repair_script("repair-id").replace('call("begin-edit", "source.txt")\n', first + 'call("begin-edit", "source.txt")\n', 1)
        self.executable.write_text(script)
        result = self.finish_step(repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertTrue(inherited.exists())
        self.assertEqual("fixed\n", self.source.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        state_path, current = workflow.history(self.run / "api")[-1][1:]
        self.assertEqual(1, current["review_fix_count"])
        decision = next((self.run / "api/author").glob("*/retry-decision.json"))
        decision.write_bytes(decision.read_bytes() + b" ")
        current["artifact_hashes"][str(decision)] = workflow.sha(decision)
        state_path.write_text(json.dumps(current))
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_partial_review_repair_retries_with_same_author_session(self):
        self.c["author_rotation"] = "resume"
        self.save("contract.json", self.c)
        self.needs_fix()
        marker = self.project / "first-resumed-repair"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit", "source.txt")\n'
                 ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                 ' for event in [{"type":"thread.started","thread_id":"writer-id"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n'
                 'assert (pathlib.Path(task["repo_path"]) / "source.txt").read_text() == "partial\\n"\n')
        self.executable.write_text(repair_script("writer-id").replace('call("begin-edit", "source.txt")\n', first + 'call("begin-edit", "source.txt")\n', 1))
        result = self.finish_step(repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_multiple_partial_review_retries_are_bound_and_charged_once(self):
        self.needs_fix()
        counter = self.project / "repair-attempt-counter"
        first = ('counter=pathlib.Path(' + repr(str(counter)) + ')\n'
                 'number=int(counter.read_text()) if counter.exists() else 0\n'
                 'counter.write_text(str(number + 1))\n'
                 'if number < 2:\n'
                 ' call("begin-edit", "source.txt")\n'
                 ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial-" + str(number) + "\\n")\n'
                 ' for event in [{"type":"thread.started","thread_id":"first-repair"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n'
                 'assert (pathlib.Path(task["repo_path"]) / "source.txt").read_text() == "partial-1\\n"\n')
        self.executable.write_text(repair_script("repair-id").replace('call("begin-edit", "source.txt")\n', first + 'call("begin-edit", "source.txt")\n', 1))
        result = self.finish_step(repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(2, result["technical_retries_used"])
        self.assertEqual(1, workflow.history(self.run / "api")[-1][2]["review_fix_count"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_reported_interruption_recovers_partial_review_repair(self):
        self.needs_fix()
        marker = self.project / "first-interrupted-repair"
        inherited = self.project / "retry-inherited"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit", "source.txt")\n'
                 ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                 ' answer=json.dumps({"status":"interrupted","reason":"context ended"})\n'
                 ' for event in [{"type":"thread.started","thread_id":"first-repair"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n'
                 'assert (pathlib.Path(task["repo_path"]) / "source.txt").read_text() == "partial\\n"\n'
                 'pathlib.Path(' + repr(str(inherited)) + ').touch()\n')
        self.executable.write_text(repair_script("repair-id").replace('call("begin-edit", "source.txt")\n', first + 'call("begin-edit", "source.txt")\n', 1))
        result = self.finish_step(repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertTrue(inherited.exists())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_reported_completed_repair_with_missing_artifacts_is_not_retried(self):
        self.needs_fix()
        code = repair_script("repair-id")
        start = code.index('call("run", "finding-proof"')
        code = code[:start] + ('answer=json.dumps({"status":"done"})\n'
            'for event in [{"type":"thread.started","thread_id":"repair-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n')
        self.executable.write_text(code)
        result = self.finish_step(repair)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("fixed\n", self.source.read_text())
        self.assertFalse(list((self.run / "operations").glob("auto-repair-*-retry-*-task.json")))

    def test_partial_review_retry_survives_controller_interruption(self):
        self.needs_fix()
        marker = self.project / "first-repair-attempt"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').write_text("x")\n'
                 ' call("begin-edit", "source.txt")\n'
                 ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                 ' for event in [{"type":"thread.started","thread_id":"first-repair"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n'
                 'assert (pathlib.Path(task["repo_path"]) / "source.txt").read_text() == "partial\\n"\n')
        self.executable.write_text(repair_script("repair-id").replace('call("begin-edit", "source.txt")\n', first + 'call("begin-edit", "source.txt")\n', 1))
        real_start = repair.phase.start
        def interrupted(*args, **kwargs):
            if "-retry-1" in args[2]:
                raise OSError("controller interrupted before retry")
            return real_start(*args, **kwargs)
        with patch.object(repair.phase, "start", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "before retry"):
                self.finish_step(repair)
        self.assertEqual("partial\n", self.source.read_text())
        result = self.finish_step(repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual("x", marker.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_edit_after_review_retry_decision_blocks_dispatch(self):
        self.needs_fix()
        marker = self.project / "first-repair-attempt"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').write_text("x")\n'
                 ' call("begin-edit", "source.txt")\n'
                 ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                 ' for event in [{"type":"thread.started","thread_id":"first-repair"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n')
        self.executable.write_text(repair_script("repair-id").replace('call("begin-edit", "source.txt")\n', first + 'call("begin-edit", "source.txt")\n', 1))
        real_start = repair.phase.start
        def interrupted(*args, **kwargs):
            if "-retry-1" in args[2]:
                raise OSError("controller interrupted before retry")
            return real_start(*args, **kwargs)
        with patch.object(repair.phase, "start", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "before retry"):
                self.finish_step(repair)
        self.source.write_text("user later edit\n")
        result = repair.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("user later edit\n", self.source.read_text())
        self.assertFalse(list((self.run / "operations").glob("auto-repair-*-retry-*-task.json")))

    def test_edit_after_failed_repair_boundary_blocks_retry_without_losing_work(self):
        self.needs_fix()
        code = repair_script("repair-id")
        start = code.index('call("run", "finding-proof"')
        code = code[:start] + ('for event in [{"type":"thread.started","thread_id":"repair-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n')
        self.executable.write_text(code)
        real_finish = repair.phase.finish
        changed = []
        def finish(*args, **kwargs):
            result = real_finish(*args, **kwargs)
            if kwargs.get("status") == "blocked" and not changed and result.get("status") == "recorded":
                self.source.write_text("user later edit\n")
                changed.append(True)
            return result
        with patch.object(repair.phase, "finish", side_effect=finish):
            result = self.finish_step(repair)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("user later edit\n", self.source.read_text())
        self.assertFalse(list((self.run / "operations").glob("auto-repair-*-retry-*-task.json")))

    def test_earlier_completed_handoff_cannot_be_hidden_by_invalid_final_message(self):
        self.needs_fix()
        code = repair_script("repair-id")
        start = code.index('call("run", "finding-proof"')
        code = code[:start] + ('answer=json.dumps({"status":"done"})\n'
            'for event in [{"type":"thread.started","thread_id":"repair-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n')
        self.executable.write_text(code)
        result = self.finish_step(repair)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("fixed\n", self.source.read_text())
        self.assertFalse(list((self.run / "operations").glob("auto-repair-*-retry-*-task.json")))

    def test_failed_process_with_reported_completion_is_not_retried(self):
        self.needs_fix()
        code = repair_script("repair-id")
        start = code.index('call("run", "finding-proof"')
        code = code[:start] + ('answer=json.dumps({"status":"done"})\n'
            'for event in [{"type":"thread.started","thread_id":"repair-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
            'sys.exit(17)\n')
        self.executable.write_text(code)
        result = self.finish_step(repair)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("fixed\n", self.source.read_text())
        self.assertFalse(list((self.run / "operations").glob("auto-repair-*-retry-*-task.json")))

    def test_failed_process_with_identified_author_and_partial_work_retries(self):
        self.needs_fix()
        marker = self.project / "first-failed-process"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit", "source.txt")\n'
                 ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                 ' print(json.dumps({"type":"thread.started","thread_id":"first-repair"}))\n'
                 ' sys.exit(17)\n'
                 'assert (pathlib.Path(task["repo_path"]) / "source.txt").read_text() == "partial\\n"\n')
        self.executable.write_text(repair_script("repair-id").replace('call("begin-edit", "source.txt")\n', first + 'call("begin-edit", "source.txt")\n', 1))
        result = self.finish_step(repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_partial_repair_with_unobserved_author_is_not_retried(self):
        self.needs_fix()
        code = repair_script("repair-id")
        start = code.index('call("run", "finding-proof"')
        code = code[:start] + ('for event in [{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n')
        self.executable.write_text(code)
        result = self.finish_step(repair)
        self.assertEqual("blocked", result["status"], result)
        self.assertIn("observed author identity", result["reason"])
        self.assertEqual("fixed\n", self.source.read_text())
        self.assertFalse(list((self.run / "operations").glob("auto-repair-*-retry-*-task.json")))

    def test_partial_review_repair_carries_a_new_prepared_file(self):
        self.needs_fix()
        marker = self.project / "first-new-file-repair"
        inherited = self.project / "new-file-inherited"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit", "new-file.txt")\n'
                 ' (pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("partial new file\\n")\n'
                 ' for event in [{"type":"thread.started","thread_id":"first-repair"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n'
                 'assert (pathlib.Path(task["repo_path"]) / "new-file.txt").read_text() == "partial new file\\n"\n'
                 'pathlib.Path(' + repr(str(inherited)) + ').touch()\n')
        self.executable.write_text(repair_script("repair-id").replace('call("begin-edit", "source.txt")\n', first + 'call("begin-edit", "source.txt")\n', 1))
        result = self.finish_step(repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertTrue(inherited.exists())
        self.assertEqual("partial new file\n", (self.repo / "new-file.txt").read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_new_file_retry_refuses_a_tampered_first_touch_record(self):
        self.needs_fix()
        marker = self.project / "first-new-file-repair"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit", "new-file.txt")\n'
                 ' (pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("partial new file\\n")\n'
                 ' for event in [{"type":"thread.started","thread_id":"first-repair"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n')
        self.executable.write_text(repair_script("repair-id").replace('call("begin-edit", "source.txt")\n', first + 'call("begin-edit", "source.txt")\n', 1))
        real_start = repair.phase.start
        def interrupted(*args, **kwargs):
            if "-retry-1" in args[2]:
                raise OSError("controller interrupted before retry")
            return real_start(*args, **kwargs)
        with patch.object(repair.phase, "start", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "before retry"):
                self.finish_step(repair)
        scope = Path(workflow.history(self.run / "api")[-1][2]["scope_path"])
        prepared = workflow.state.touched_scope.journal_path(scope) / "prepared" / (workflow.state.digest("new-file.txt") + ".json")
        record = json.loads(prepared.read_text())
        record["baseline"]["state"] = "forged"
        prepared.write_text(json.dumps(record))
        result = repair.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("partial new file\n", (self.repo / "new-file.txt").read_text())
        self.assertFalse(list((self.run / "operations").glob("auto-repair-*-retry-*-task.json")))

    def test_partial_repair_at_zero_technical_budget_is_preserved(self):
        self.c["autonomy"]["technical_retries"] = 0
        self.save("contract.json", self.c)
        self.needs_fix()
        code = repair_script("repair-id")
        start = code.index('call("run", "finding-proof"')
        code = code[:start] + ('for event in [{"type":"thread.started","thread_id":"repair-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n')
        self.executable.write_text(code)
        result = self.finish_step(repair)
        self.assertEqual("blocked", result["status"], result)
        self.assertIn("technical retries exhausted", result["reason"])
        self.assertEqual("fixed\n", self.source.read_text())
        self.assertFalse(list((self.run / "operations").glob("auto-repair-*-retry-*-task.json")))

    def test_exhausted_budget_prevents_repair_task_or_phase_creation(self):
        self.c["autonomy"]["review_fix_limit"] = 0
        self.save("contract.json", self.c)
        self.needs_fix()
        self.executable.write_text(repair_script("repair-id"))
        result = self.finish_step(repair)
        self.assertEqual("blocked", result["status"])
        self.assertEqual("budget-exhausted", result["precheck"]["blocker"]["code"])
        self.assertFalse(list((self.run / "operations").glob("auto-repair-*-task.json")))
        self.assertFalse(list((self.run / "telemetry").glob("auto-repair-*-start.json")))

    def test_resume_policy_continues_the_same_author_session(self):
        self.c["author_rotation"] = "resume"
        self.save("contract.json", self.c)
        self.needs_fix()
        self.executable.write_text(repair_script("writer-id"))
        result = self.finish_step(repair)
        self.assertEqual("edited-unverified", result["status"], result)
        current = workflow.history(self.run / "api")[-1][2]
        self.assertFalse(current.get("capsule_handoff"))
        task = json.loads((self.run / "operations" / (result["phase_id"] + "-task.json")).read_text())
        self.assertEqual("writer-id", task["argv"][task["argv"].index("resume") + 1])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        excluded = "operations/" + current["implementation_phase_id"] + "-role.json"
        value = workflow.with_read_policy(workflow.contract(self.contract), ((str(self.run), (excluded,)),))
        events = workflow.history(self.run / "api", value)
        with patch.object(workflow.agent_repair_proof_module.agent, "load_task",
                          side_effect=AssertionError("Excluded original role was accessed")):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.agent_repair_proof(self.contract, value, "api", events[-2][1], events[-2][2], events[-1][2],
                                            workflow.event_manifest(value, "api", events[-1][2]))

    def test_resume_refuses_a_role_changed_since_the_original_author(self):
        self.c["author_rotation"] = "resume"
        self.save("contract.json", self.c)
        self.needs_fix()
        role = self.project / ".codex/agents/implementer.toml"
        role.write_text('name = "implementer"\ndeveloper_instructions = "Different instructions"\n')
        self.executable.write_text(repair_script("writer-id"))
        with self.assertRaisesRegex(ValueError, "role differs from the original author session"):
            repair.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
        self.assertEqual("after\n", self.source.read_text())
        self.assertFalse(list((self.run / "telemetry").glob("auto-repair-*-start.json")))

    def test_second_review_repair_uses_the_new_author_capsule_and_cumulative_budget(self):
        self.needs_fix()
        self.executable.write_text(repair_script("repair-id"))
        first = self.finish_step(repair)
        self.assertEqual("edited-unverified", first["status"], first)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning", "status": "regressed",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "null returns wrong result", "verification_expectation": "verify result",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "empirical"}
        self.move("needs-fix", review_path=self.review([finding]))
        self.executable.write_text(repair_script("repair-2").replace('write_text("fixed\\n")', 'write_text("fixed2\\n")'))
        second = self.finish_step(repair)
        self.assertEqual("edited-unverified", second["status"], second)
        current = workflow.history(self.run / "api")[-1][2]
        self.assertEqual((2, "repair-2"), (current["review_fix_count"], current["current_author_agent_id"]))
        self.assertEqual(first["capsule_path"], current["capsule_handoff"]["capsule_path"])
        self.assertEqual("fixed2\n", self.source.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_completed_repair_response_survives_worker_loss(self):
        self.needs_fix()
        marker, release = self.project / "repair-started", self.project / "repair-release"
        self.addCleanup(release.touch)
        code = repair_script("repair-id").replace('answer = json.dumps(',
            'import time\nmarker=pathlib.Path(' + repr(str(marker)) + ')\n'
            'release=pathlib.Path(' + repr(str(release)) + ')\nmarker.touch()\n'
            'while not release.exists(): time.sleep(.02)\nanswer = json.dumps(')
        self.executable.write_text(code)
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        started = repair.advance(*args, verify_models=False)
        deadline = time.monotonic() + 40
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(marker.exists())
        os.kill(started["worker_pid"], signal.SIGKILL)
        release.touch()
        deadline = time.monotonic() + 90
        result = {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            result = repair.advance(*args, verify_models=False)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-repair-*-task.json"))))
        end = json.loads((self.run / "telemetry" / (result["phase_id"] + "-end.json")).read_text())
        self.assertTrue(any(name.endswith("-process-end.json") for name in end["agent_operation_artifact_hashes"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        lock = os.open(self.run / "operations" / (result["phase_id"] + ".lock"), os.O_RDONLY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
            operation = repair.phase.agent_operation
            original_inspect = operation.operation_journal._inspect_at
            def substituted(parent, identifier):
                observed = original_inspect(parent, identifier)
                observed["process"] = {**observed["process"], "deadline_expired": True, "forced_kill": True}
                return observed
            with patch.object(operation.operation_journal, "_inspect_at", side_effect=substituted):
                with self.assertRaisesRegex(ValueError, "process changed during inspection"):
                    operation.inspect(self.run / "operations", result["phase_id"], recorded_end=end)
            process_end = self.run / "operations" / (result["phase_id"] + "-process-end.json")
            process_end.write_bytes(process_end.read_bytes() + b" ")
            with self.assertRaises(ValueError):
                workflow.validate_history(self.contract, "api")
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            os.close(lock)

    def test_interruption_after_checkpoint_publication_reuses_the_same_repair(self):
        self.needs_fix()
        self.executable.write_text(repair_script("repair-id"))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        initial = repair.advance(*args, verify_models=False)
        identifier = initial["phase_id"]
        publish = repair.implementation.publish_once

        def interrupt(contract, destination, value, **kwargs):
            result = publish(contract, destination, value, **kwargs)
            if destination.name == "checkpoint.json":
                raise TypeError("controller interrupted after checkpoint")
            return result

        with patch.object(repair.implementation, "publish_once", side_effect=interrupt):
            with self.assertRaisesRegex(TypeError, "controller interrupted"):
                self.finish_step(repair)
        self.assertFalse((self.run / "telemetry" / (identifier + "-end.json")).exists())
        checkpoint = self.run / "api/author" / identifier / "checkpoint.json"
        saved = checkpoint.read_bytes()
        result = self.finish_step(repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(identifier, result["phase_id"])
        self.assertEqual(saved, checkpoint.read_bytes())
        self.assertEqual(1, workflow.history(self.run / "api")[-1][2]["review_fix_count"])
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-repair-*-task.json"))))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_missing_repair_handoff_file_is_blocked(self):
        self.needs_fix()
        script = repair_script("repair-id").replace('answer = json.dumps(', 'draft.unlink()\nanswer = json.dumps(', 1)
        self.executable.write_text(script)
        result = self.finish_step(repair)
        self.assertEqual("blocked", result["status"], result)
        end = self.run / "telemetry" / (result["phase_id"] + "-end.json")
        self.assertEqual("blocked", json.loads(end.read_text())["status"])

    def test_interruption_after_capsule_sealing_reuses_the_same_repair(self):
        self.needs_fix()
        self.executable.write_text(repair_script("repair-id"))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        outcome = repair.advance(*args, verify_models=False)
        deadline = time.monotonic() + 90
        with patch.object(repair.review, "helper", side_effect=OSError("controller interrupted")):
            while time.monotonic() < deadline:
                time.sleep(.02)
                try:
                    outcome = repair.advance(*args, verify_models=False)
                except OSError as error:
                    self.assertIn("controller interrupted", str(error))
                    break
            else:
                self.fail(f"Repair did not reach transition: {outcome}")
        self.assertEqual("needs-fix", workflow.history(self.run / "api")[-1][2]["status"])
        request_path = next((self.run / "api/author").glob("auto-repair-*/transition-request.json"))
        forged = json.loads(request_path.read_text())
        for field in ("repair_task_path", "repair_capsule_path", "repair_plan_path", "repair_matrix_path", "current_capsule_path"):
            forged.pop(field, None)
        forged_path = self.save("forged-repair-request.json", forged)
        next_state = self.run / "api" / f"state-{len(workflow.history(self.run / 'api')) + 1}.json"
        with self.assertRaisesRegex(ValueError, "task, capsule or plan path mismatch"):
            workflow.transition(self.contract, "api", forged_path, str(next_state))
        self.assertFalse(next_state.exists())
        result = repair.advance(*args, verify_models=False)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-repair-*-task.json"))))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_changed_draft_is_rejected_before_repair_capsule_publication(self):
        self.needs_fix()
        self.executable.write_text(repair_script("repair-id"))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        outcome = repair.advance(*args, verify_models=False)
        helper = repair.implementation.artifact_helper

        def interrupt_capsule(project, *arguments):
            if "capsule" in arguments:
                raise OSError("controller interrupted")
            return helper(project, *arguments)

        deadline = time.monotonic() + 90
        with patch.object(repair.implementation, "artifact_helper", side_effect=interrupt_capsule):
            while time.monotonic() < deadline:
                time.sleep(.02)
                try:
                    outcome = repair.advance(*args, verify_models=False)
                except OSError as error:
                    self.assertIn("controller interrupted", str(error))
                    break
            else:
                self.fail(f"Repair did not reach capsule publication: {outcome}")
        checkpoint = next((self.run / "api/author").glob("auto-repair-*/checkpoint.json"))
        draft = Path(json.loads(checkpoint.read_text())["capsule_draft_path"])
        original = draft.read_bytes()
        modified = json.loads(original)
        modified["task"] = "different draft"
        draft.write_text(json.dumps(modified))
        with self.assertRaisesRegex(ValueError, "handoff changed after phase end"):
            repair.advance(*args, verify_models=False)
        self.assertFalse(list((draft.parent / "capsules").glob("*.intent.json")))
        draft.write_bytes(original)
        result = repair.advance(*args, verify_models=False)
        self.assertEqual("edited-unverified", result["status"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])


if __name__ == "__main__":
    unittest.main()
