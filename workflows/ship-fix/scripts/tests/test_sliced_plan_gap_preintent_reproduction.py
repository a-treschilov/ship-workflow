"""A checker gap is repaired by the original slice authors and independently rechecked."""

import importlib.util
import hashlib
import json
from pathlib import Path
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_autonomous_slice_implementation import (
    AutomaticTwoSliceTests, auto, combined_host_script, slice_accept, slice_checks, slice_review, workflow,
)


def gap_host_script():
    code = combined_host_script()
    insertion = '''if prompt.startswith("Bound slice plan-gap repair inputs"):
 item=bound["slice_id"]
 task_path=bound["task_path"]
 task=json.loads(pathlib.Path(task_path).read_text())
 evidence=pathlib.Path(task["evidence_dir"]); evidence.mkdir(parents=True,exist_ok=True)
 helper=".agents/workflows/ship-fix/scripts/ship_artifacts.py"
 def call(*args):
  return subprocess.run([sys.executable,"-I","-B",helper,"--task",task_path,*args],capture_output=True,text=True,check=True).stdout.strip()
 filename=item+".txt"
 call("begin-edit",filename)
 (pathlib.Path(task["repo_path"])/filename).write_text(item+"2\\n")
 rows=evidence/"rows.json"
 rows.write_text(json.dumps([{"criterion_id":"fix.ac-1","part":"part "+item,"assertion":"part asserted","status":"unverified","reason":"independent acceptance pending","runs":[]}]))
 matrix=call("matrix",str(rows)).split("matrix: ",1)[1]
 draft=evidence/"draft.json"
 draft.write_text(json.dumps({"task":"repair","decisions":[],"invariants":[],"files":[],"pitfalls":[],"verify":[],"do_not_touch":[],"open_items":[]}))
 call("scope-check"); call("capsule-check",str(draft))
 answer=json.dumps({"status":"done","matrix":matrix,"capsule":str(draft)})
 for e in [{"type":"thread.started","thread_id":"author-"+item},{"type":"item.completed","item":{"type":"agent_message","text":answer}},{"type":"turn.completed","usage":{}}]: print(json.dumps(e))
 sys.exit(0)
if prompt.startswith("Bound assessment inputs") and ((pathlib.Path(bound["repo_path"])/"a.txt").read_text()!="a2\\n" or (pathlib.Path(bound["repo_path"])/"b.txt").read_text()!="b2\\n"):
 answer=json.dumps({"assessment":{"requirements_match":True,"criteria":[{"criterion_id":"fix.ac-1","implementation":"partial","verification":"unverified","reason":"both parts need correction","evidence_paths":[]}]},"static_evidence":[]})
 for e in [{"type":"thread.started","thread_id":"checker-repo"},{"type":"item.completed","item":{"type":"agent_message","text":answer}},{"type":"turn.completed","usage":{}}]: print(json.dumps(e))
 sys.exit(0)
'''
    anchor = 'bound=json.loads(prompt.splitlines()[1])\n'
    assert anchor in code
    code = code.replace(anchor, anchor + insertion, 1)
    old = '"round":1,"source_fingerprint"'
    new = '"round":json.loads(pathlib.Path(bound["state_path"]).read_text()).get("latest_review_round",0)+1,"source_fingerprint"'
    assert old in code
    return code.replace(old, new, 1)


class SlicedPlanGapPreintentTests(AutomaticTwoSliceTests):
    def test_absent_plan_gap_worker_uses_new_attempt(self):
        self.prepare_run(check_code=getattr(self, "slice_check_code", "print('slice check passed')"),
                         gate_code="print('gate passed')", checker=True,
                         complete_inventory=True, full_repair_policy=True,
                         technical_retries=0 if getattr(self, "exhausted", False) else 2 if getattr(self, "mixed", False) else 1)
        script = self.host_code() if hasattr(self, "host_code") else gap_host_script()
        if getattr(self, "mixed", False):
            injection = ''' marker=pathlib.Path({marker!r})
 if item=="a" and not marker.exists():
  marker.touch()
  (pathlib.Path(task["repo_path"])/filename).write_text("partial\\n")
  for e in [{{"type":"thread.started","thread_id":"author-a"}},{{"type":"item.completed","item":{{"type":"agent_message","text":"not json"}}}},{{"type":"turn.completed","usage":{{}}}}]: print(json.dumps(e))
  sys.exit(0)
'''.format(marker=str(self.project / "slice-gap-partial-once"))
            anchor = ' call("begin-edit",filename)\n'
            self.assertIn(anchor, script)
            script = script.replace(anchor, anchor + injection, 1)
        self.executable.write_text(script)
        path = Path(__file__).resolve().parents[2] / "lib/autonomous_schedule.py"
        spec = importlib.util.spec_from_file_location("ship_test_sliced_plan_gap_coordinator", path)
        schedule = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(schedule)
        selection, _, _, _, _, gate = schedule.slice_components()
        components = (selection, auto, slice_checks, slice_review, slice_accept, gate)
        coordinator = schedule.load("autonomous_slice_plan_gap")
        original_load = schedule.load
        dispatch = coordinator.load("slice_plan_gap_dispatch")
        original_coordinator_load = coordinator.load
        implementation = dispatch.load("autonomous_implementation")
        original_dispatch_load = dispatch.load
        actual_start = implementation.phase.agent_operation.start
        starts = []
        def intercept(directory, identifier):
            if not identifier.startswith("auto-slice-plan-gap-"):
                return actual_start(directory, identifier)
            reverse = getattr(self, "reverse", False)
            if reverse and not starts:
                starts.append(identifier)
                return actual_start(directory, identifier)
            fail_retry = reverse and identifier.endswith("-retry-1") and identifier not in starts
            if "-retry-" in identifier and not fail_retry:
                starts.append(identifier)
                if not getattr(self, "complete_run", False):
                    raise RuntimeError("new plan-gap attempt dispatched")
                return actual_start(directory, identifier)
            if starts and identifier != starts[0] and not fail_retry:
                return actual_start(directory, identifier)
            starts.append(identifier)
            task = json.loads((directory / (identifier + "-task.json")).read_text())
            launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                      "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                      "policy_contract": task["contract_path"]}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("plan-gap worker failed before intent")
            if getattr(self, "mutate_source", False):
                (self.repo / "b.txt").write_text("user work\n")
            if starts.count(identifier) > 1:
                raise RuntimeError("same failed plan-gap attempt relaunched")
            return None
        def coordinator_load(name):
            return dispatch if name == "slice_plan_gap_dispatch" else original_coordinator_load(name)
        def dispatch_load(name):
            return implementation if name == "autonomous_implementation" else original_dispatch_load(name)
        def loaded(name):
            if name == "autonomous_slice_plan_gap":
                return SimpleNamespace(advance=lambda *args: coordinator.advance(*args, verify_models=False))
            return original_load(name)
        args = (self.project, self.contract, "codex", str(self.executable))
        deadline = time.monotonic() + 1800
        with patch.object(coordinator, "load", side_effect=coordinator_load), \
                patch.object(dispatch, "load", side_effect=dispatch_load), \
                patch.object(implementation.phase.agent_operation, "start", side_effect=intercept), \
                patch.object(implementation.review, "ensure_models"), \
                patch.object(schedule, "slice_components", return_value=components), \
                patch.object(schedule, "load", side_effect=loaded), \
                patch.object(auto.implementation.review, "ensure_models"), \
                patch.object(slice_review.repository_review, "ensure_models"), \
                patch.object(schedule.review, "ensure_models"), \
                patch.object(schedule.assessment.review, "ensure_models"):
            while time.monotonic() < deadline:
                try:
                    result = schedule.step(*args)
                except RuntimeError as error:
                    if str(error) != "new plan-gap attempt dispatched":
                        raise
                    break
                if result["status"] in {"completed", "blocked"}:
                    break
                time.sleep(.1)
        if getattr(self, "mutate_source", False):
            self.assertEqual("blocked", result["status"], result)
            self.assertEqual("user work\n", (self.repo / "b.txt").read_text())
            self.assertFalse(list((self.run / "operations").glob(starts[0] + "-retry-*-task.json")))
            return
        if getattr(self, "exhausted", False):
            self.assertEqual("blocked", result["status"], result)
            self.assertFalse(any("-retry-" in item for item in starts), starts)
            return
        self.assertTrue(any("-retry-" in item for item in starts), starts)
        if getattr(self, "mixed", False):
            self.assertGreaterEqual(len({item for item in starts if "-retry-" in item}), 2, starts)
        if getattr(self, "complete_run", False):
            self.assertEqual("completed", result["status"], result)
            events = workflow.history(self.run / "api")
            gaps = [event for _, _, event in events if event.get("slice_plan_gap_recovery_path")]
            self.assertEqual(1, len(gaps))
            self.assertEqual(1, gaps[0]["review_fix_count"])
            self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_unstarted_plan_gap_repair_reaches_independent_completion(self):
        self.complete_run = True
        self.test_absent_plan_gap_worker_uses_new_attempt()

    def test_changed_full_source_is_preserved(self):
        self.mutate_source = True
        self.test_absent_plan_gap_worker_uses_new_attempt()

    def test_unstarted_then_partial_plan_gap_reaches_completion(self):
        self.mixed = True
        self.complete_run = True
        self.test_absent_plan_gap_worker_uses_new_attempt()

    def test_partial_then_unstarted_plan_gap_reaches_completion(self):
        self.mixed = True
        self.reverse = True
        self.complete_run = True
        self.test_absent_plan_gap_worker_uses_new_attempt()

    def test_exhausted_budget_does_not_launch_retry(self):
        self.exhausted = True
        self.test_absent_plan_gap_worker_uses_new_attempt()


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(SlicedPlanGapPreintentTests(name) for name in (
        "test_absent_plan_gap_worker_uses_new_attempt", "test_unstarted_plan_gap_repair_reaches_independent_completion",
        "test_changed_full_source_is_preserved", "test_exhausted_budget_does_not_launch_retry",
        "test_unstarted_then_partial_plan_gap_reaches_completion",
        "test_partial_then_unstarted_plan_gap_reaches_completion"))
