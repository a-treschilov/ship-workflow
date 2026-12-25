"""A failed slice gate repair launch should be retried without another gate reservation."""

import hashlib
import importlib.util
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_autonomous_slice_implementation import AutonomousSliceImplementationTests, auto, slice_checks, workflow


path = Path(__file__).resolve().parents[2] / "lib/autonomous_slice_gate_repair.py"
spec = importlib.util.spec_from_file_location("ship_test_gate_preintent", path)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


class SliceGatePreintentTests(AutonomousSliceImplementationTests):
    def failed_launch(self, technical_retries=1, git=False, defer=False):
        if git:
            for command in (("init",), ("config", "user.name", "Workflow Test"),
                            ("config", "user.email", "workflow@example.invalid"), ("add", "."),
                            ("commit", "-m", "initial")):
                subprocess.run(["git", *command], cwd=self.repo, check=True, capture_output=True)
            self.initial_repo = self.cap(["a.txt", "b.txt"], "repo-initial-git.json")
            self.bases = {"a": self.cap(["a.txt"], "base-a-git.json"),
                          "b": self.cap(["b.txt"], "base-b-git.json")}
        code = "import pathlib,sys; sys.exit(0 if pathlib.Path('a.txt').read_text()=='a2\\n' else 1)"
        args, _ = self.prepare_run(check_code=code, technical_retries=technical_retries, full_repair_policy=True,
                                   complete_inventory=git)
        self.assertEqual("implemented", self.run_step(auto, args)["status"])
        self.assertEqual("blocked", self.run_step(slice_checks, (self.project, self.contract, "api", "a"))["status"])
        if defer:
            return args, None
        with patch.object(gate.phase.agent_operation, "start", return_value=None):
            first = gate.advance(*args, verify_models=False)
        self.assertEqual("running", first["status"], first)
        identifier = first["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("gate repair failed before intent")
        return args, identifier

    def test_unstarted_gate_repair_is_retried(self):
        args, identifier = self.failed_launch()
        with patch.object(gate.phase.agent_operation, "start", return_value=None):
            result = gate.advance(*args, verify_models=False)
            self.assertEqual("running", result["status"], result)
            result = gate.advance(*args, verify_models=False)
        self.assertEqual("running", result["status"], result)
        self.assertEqual(identifier + "-retry-1", result["phase_id"])

    def test_retired_bound_gate_author_audits_under_stricter_policy(self):
        args, identifier = self.failed_launch()
        contract = Path(self.contract)
        selected = workflow.sha(contract)
        operations = self.run / "operations"
        launch_path = operations / (identifier + "-worker-request.json")
        launch = json.loads(launch_path.read_text())
        with gate.runtime.state.controller_binding.scope(contract, (), selected):
            binding = gate.journal.worker_binding_record(identifier, gate.runtime.state.controller_binding.current())
            binding_path = operations / (identifier + "-worker-binding.json")
            gate.journal.publish(binding_path, binding, policy_contract=str(contract))
            launch["worker_binding_sha256"] = workflow.sha(binding_path)
            launch_path.write_text(json.dumps(launch))
            retired = gate.advance(*args, verify_models=False)
        self.assertEqual("running", retired["status"], retired)
        start = json.loads((self.run / "telemetry" / (identifier + "-start.json")).read_text())
        stricter = ((str(self.repo.resolve()), ("private",)),)
        with gate.runtime.state.controller_binding.scope(contract, stricter, selected):
            value = workflow.contract(str(contract))
            paths = gate.load("slice_gate_preintent").validate(contract, value, "api", "a", identifier,
                start["previous_state_path"], start["gate_reservation_state_path"], workflow=workflow,
                journal=gate.journal, agent=gate.phase.agent_operation, live=False)
        self.assertIn(str(binding_path), paths)

    def test_changed_source_is_preserved_before_retirement(self):
        args, identifier = self.failed_launch()
        path = self.repo / "a.txt"
        path.write_text("user work\n")
        result = gate.advance(*args, verify_models=False)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("user work\n", path.read_text())
        self.assertFalse((self.run / "operations" / (identifier + "-slice-gate-retired.json")).exists())

    def test_exhausted_technical_budget_does_not_start_retry(self):
        args, identifier = self.failed_launch(technical_retries=0)
        first = gate.advance(*args, verify_models=False)
        self.assertEqual("running", first["status"], first)
        result = gate.advance(*args, verify_models=False)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Slice gate repair technical retries exhausted", result["reason"])
        self.assertEqual(str(self.run / "operations" / (identifier + "-worker-stderr")), result["diagnostic_path"])
        self.assertEqual(str(self.run / "operations" / (identifier + "-slice-gate-retired.json")),
                         result["evidence_paths"]["retirement"])
        self.assertIn(result["diagnostic_path"], result["evidence_paths"]["supporting"])
        self.assertFalse(list((self.run / "operations").glob(identifier + "-retry-*-task.json")))

    def test_changed_source_after_retirement_prevents_dispatch(self):
        args, identifier = self.failed_launch()
        result = gate.advance(*args, verify_models=False)
        self.assertEqual("running", result["status"], result)
        self.assertTrue((self.run / "operations" / (identifier + "-slice-gate-retired.json")).exists())
        path = self.repo / "a.txt"
        path.write_text("new user work\n")
        with self.assertRaises(ValueError):
            gate.advance(*args, verify_models=False)
        self.assertEqual("new user work\n", path.read_text())

    def test_missing_retirement_boundary_does_not_restart_prior_author(self):
        args, identifier = self.failed_launch()
        with patch.object(gate.phase.agent_operation, "start", return_value=None):
            first = gate.advance(*args, verify_models=False)
            self.assertEqual("running", first["status"], first)
            second = gate.advance(*args, verify_models=False)
            self.assertEqual(identifier + "-retry-1", second["phase_id"])
            (self.run / "operations" / (identifier + "-slice-gate-retired.json")).unlink()
            with self.assertRaisesRegex(ValueError, "missing earlier boundary"):
                gate.advance(*args, verify_models=False)

    def test_unstarted_gate_repair_completes_and_audits(self, partial=False, git=False, reverse=False, twice=False):
        args, identifier = self.failed_launch(technical_retries=2 if partial or twice else 1, git=git, defer=reverse)
        script = '''#!{python}
import json,pathlib,subprocess,sys
bound=json.loads(sys.stdin.read().splitlines()[1])
task_path=bound["task_path"]
task=json.loads(pathlib.Path(task_path).read_text())
evidence=pathlib.Path(task["evidence_dir"])
evidence.mkdir(parents=True,exist_ok=True)
helper=".agents/workflows/ship-fix/scripts/ship_artifacts.py"
def call(*args):
 return subprocess.run([sys.executable,"-I","-B",helper,"--task",task_path,*args],capture_output=True,text=True,check=True).stdout.strip()
call("begin-edit","a.txt")
(pathlib.Path(task["repo_path"])/"a.txt").write_text("a2\\n")
draft=evidence/"draft.json"
draft.write_text(json.dumps({{"task":"repair","decisions":[],"invariants":[],"files":[],"pitfalls":[],"verify":[],"do_not_touch":[],"open_items":[]}}))
call("scope-check")
call("capsule-check",str(draft))
answer=json.dumps({{"status":"done","capsule":str(draft)}})
for event in [{{"type":"thread.started","thread_id":"author-a"}},{{"type":"item.completed","item":{{"type":"agent_message","text":answer}}}},{{"type":"turn.completed","usage":{{}}}}]: print(json.dumps(event))
'''.format(python=sys.executable)
        if partial:
            marker = self.project / "partial-gate-repair"
            first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                     ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                     ' call("begin-edit","a.txt")\n'
                     ' (pathlib.Path(task["repo_path"])/"a.txt").write_text("partial\\n")\n'
                     ' call("scope-check")\n'
                     ' for event in [{"type":"thread.started","thread_id":"author-a"},'
                     '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                     '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                     ' sys.exit(0)\n'
                     'assert (pathlib.Path(task["repo_path"])/"a.txt").read_text()=="partial\\n"\n')
            script = script.replace('call("begin-edit","a.txt")\n', first + 'call("begin-edit","a.txt")\n', 1)
        self.executable.write_text(script)
        real_start = gate.phase.agent_operation.start
        def intercept(directory, phase_id):
            if not (reverse or twice) or not phase_id.endswith("-retry-1"):
                return real_start(directory, phase_id)
            task = json.loads((directory / (phase_id + "-task.json")).read_text())
            launch = {"schema_version": 1, "id": phase_id, "argv": task["argv"], "cwd": task["cwd"],
                      "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                      "policy_contract": task["contract_path"]}
            (directory / (phase_id + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (phase_id + "-worker-stderr")).write_text("retry failed before intent")
            return None
        with patch.object(gate.phase.agent_operation, "start", side_effect=intercept):
            result = gate.advance(*args, verify_models=False)
            if reverse:
                identifier = result["phase_id"]
            deadline = time.monotonic() + 600
            while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
                time.sleep(.05)
                result = gate.advance(*args, verify_models=False)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(identifier + ("-retry-2" if partial or twice else "-retry-1"), result["phase_id"])
        self.assertEqual("a2\n", (self.repo / "a.txt").read_text())
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])
        retired = identifier + ("-retry-1" if reverse else "")
        (self.run / "operations" / (retired + "-worker-stderr")).write_text("tampered")
        with self.assertRaises(ValueError):
            workflow.audit_slice_history(self.contract, "api", "a", strict=True)

    def test_unstarted_then_partial_gate_repair_preserves_lineage(self):
        self.test_unstarted_gate_repair_completes_and_audits(partial=True)

    def test_unstarted_git_gate_repair_completes_and_audits(self):
        self.test_unstarted_gate_repair_completes_and_audits(git=True)

    def test_partial_then_unstarted_gate_repair_preserves_lineage(self):
        self.test_unstarted_gate_repair_completes_and_audits(partial=True, reverse=True)

    def test_two_unstarted_gate_repairs_preserve_lineage(self):
        self.test_unstarted_gate_repair_completes_and_audits(twice=True)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(SliceGatePreintentTests(name) for name in (
        "test_unstarted_gate_repair_is_retried", "test_retired_bound_gate_author_audits_under_stricter_policy",
        "test_unstarted_gate_repair_completes_and_audits",
        "test_unstarted_then_partial_gate_repair_preserves_lineage",
        "test_partial_then_unstarted_gate_repair_preserves_lineage",
        "test_two_unstarted_gate_repairs_preserve_lineage",
        "test_unstarted_git_gate_repair_completes_and_audits",
        "test_changed_source_is_preserved_before_retirement", "test_exhausted_technical_budget_does_not_start_retry",
        "test_changed_source_after_retirement_prevents_dispatch",
        "test_missing_retirement_boundary_does_not_restart_prior_author"))
