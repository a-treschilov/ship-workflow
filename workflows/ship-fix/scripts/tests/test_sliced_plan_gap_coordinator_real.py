"""A checker gap is repaired by the original slice authors and independently rechecked."""

import importlib.util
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


class SlicedPlanGapCoordinatorRealTests(AutomaticTwoSliceTests):
    def test_checker_gap_reopens_contributors_and_rechecks_to_completion(self):
        self.prepare_run(check_code=getattr(self, "slice_check_code", "print('slice check passed')"),
                         gate_code="print('gate passed')", checker=True,
                         complete_inventory=True, full_repair_policy=True)
        self.executable.write_text(self.host_code() if hasattr(self, "host_code") else gap_host_script())
        path = Path(__file__).resolve().parents[2] / "lib/autonomous_schedule.py"
        spec = importlib.util.spec_from_file_location("ship_test_sliced_plan_gap_coordinator", path)
        schedule = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(schedule)
        selection, _, _, _, _, gate = schedule.slice_components()
        components = (selection, auto, slice_checks, slice_review, slice_accept, gate)
        coordinator = schedule.load("autonomous_slice_plan_gap")
        original_load = schedule.load
        def loaded(name):
            if name == "autonomous_slice_plan_gap":
                return SimpleNamespace(advance=lambda *args: coordinator.advance(*args, verify_models=False))
            return original_load(name)
        args = (self.project, self.contract, "codex", str(self.executable))
        deadline = time.monotonic() + 1800
        with patch.object(schedule, "slice_components", return_value=components), \
                patch.object(schedule, "load", side_effect=loaded), \
                patch.object(auto.implementation.review, "ensure_models"), \
                patch.object(slice_review.repository_review, "ensure_models"), \
                patch.object(schedule.review, "ensure_models"), \
                patch.object(schedule.assessment.review, "ensure_models"):
            while time.monotonic() < deadline:
                result = schedule.step(*args)
                if result["status"] in {"completed", "blocked"}:
                    break
                time.sleep(.1)
        if getattr(self, "expect_check_failure", False):
            self.assertEqual("blocked", result["status"], result)
            self.assertTrue(result.get("repairable_failures"), result)
            return
        self.assertEqual("completed", result["status"], result)
        events = workflow.history(self.run / "api")
        gaps = [event for _, _, event in events if event.get("slice_plan_gap_recovery_path")]
        self.assertEqual(1, len(gaps))
        self.assertEqual("plan-gap", gaps[0]["action"])
        self.assertEqual(1, gaps[0]["review_fix_count"])
        for item in ("a", "b"):
            history = workflow.history(self.run / "api/slices" / item)
            self.assertEqual("accepted", history[-1][2]["status"])
            self.assertGreaterEqual(history[-1][2]["latest_review_round"], 2)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SlicedPlanGapCoordinatorRealTests("test_checker_gap_reopens_contributors_and_rechecks_to_completion")])
