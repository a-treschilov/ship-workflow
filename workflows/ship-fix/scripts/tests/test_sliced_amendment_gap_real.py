"""An added requirement is repaired across original slice scopes and rechecked."""

import copy
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_sliced_plan_gap_preintent_reproduction import (AutomaticTwoSliceTests, auto, gap_host_script,
    slice_accept, slice_checks, slice_review, workflow)


def host_script(*, leave_b_unchanged=False):
    code = gap_host_script()
    assessment = '''if prompt.startswith("Bound assessment inputs"):
 root=pathlib.Path(bound["repo_path"])
 done=(root/"a.txt").read_text()=="a2\\n" and (root/"b.txt").read_text()=="b2\\n"
 original={"criterion_id":"fix.ac-1","implementation":"met","verification":"verified","reason":"inspected", "evidence_paths":["evidence:original"]}
 extra={"criterion_id":"fix.added","implementation":"met" if done else "partial","verification":"verified" if done else "unverified","reason":"inspected" if done else "both parts need correction","evidence_paths":["evidence:added"] if done else []}
 inspections=[{"id":"original","criterion_id":"fix.ac-1","assertion":"original behavior","sites":["a.txt","b.txt"],"environment":"fixture","data_scope":"null"}]
 if done: inspections.append({"id":"added","criterion_id":"fix.added","assertion":"added behavior","sites":["a.txt","b.txt"],"environment":"fixture","data_scope":"null"})
 answer=json.dumps({"assessment":{"requirements_match":True,"criteria":[original,extra]},"static_evidence":inspections})
 for e in [{"type":"thread.started","thread_id":"checker-repo"},{"type":"item.completed","item":{"type":"agent_message","text":answer}},{"type":"turn.completed","usage":{}}]: print(json.dumps(e))
 sys.exit(0)
'''
    anchor = 'bound=json.loads(prompt.splitlines()[1])\n'
    assert anchor in code
    code = code.replace(anchor, anchor + assessment, 1)
    if leave_b_unchanged:
        edit = ' call("begin-edit",filename)\n (pathlib.Path(task["repo_path"])/filename).write_text(item+"2\\n")\n'
        assert edit in code
        code = code.replace(edit, ' if item=="a":\n  call("begin-edit",filename)\n'
                                  '  (pathlib.Path(task["repo_path"])/filename).write_text(item+"2\\n")\n', 1)
        code = code.replace('(root/"b.txt").read_text()=="b2\\n"', '(root/"b.txt").read_text()=="b1\\n"', 1)
    return code


class SlicedAmendmentGapRealTests(AutomaticTwoSliceTests):
    def test_new_requirement_repairs_and_completes_with_independent_evidence(self):
        self.prepare_run(check_code="print('slice check passed')", gate_code="print('gate passed')", checker=True,
                         complete_inventory=True, full_repair_policy=True)
        audit = workflow.validate_history(self.contract, "api")
        criterion = copy.deepcopy(self.c["criteria"][0])
        criterion.update(id="fix.added", requirement="Both slices expose the new behavior", verification="Inspect both")
        approval = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
                    "contract_sha256": workflow.sha(self.contract), "previous_amendment_sha256": None,
                    "previous_states": {"api": {"path": audit["state_path"], "sha256": audit["state_sha256"],
                                                 "history_sha256": audit["history_sha256"]}},
                    "approved_by": "user", "decision": "approve", "user_question": "Add requirement?",
                    "user_answer": "Yes", "reason": "Approved addition", "approved_at": datetime.now(timezone.utc).isoformat(),
                    "criteria": [criterion]}
        first_amendment = workflow.register_fix_amendment(self.contract, approval)
        self.executable.write_text(host_script(leave_b_unchanged=getattr(self, "leave_b_unchanged", False)))
        path = Path(__file__).resolve().parents[2] / "lib/autonomous_schedule.py"
        spec = importlib.util.spec_from_file_location("ship_test_added_slice_gap_schedule", path)
        scheduler = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(scheduler)
        selection, _, _, _, _, gate = scheduler.slice_components()
        components = (selection, auto, slice_checks, slice_review, slice_accept, gate)
        coordinator = scheduler.load("autonomous_slice_plan_gap")
        original_load = scheduler.load
        def load(name):
            if name == "autonomous_slice_plan_gap":
                return SimpleNamespace(advance=lambda *args: coordinator.advance(*args, verify_models=False))
            return original_load(name)
        args = (self.project, self.contract, "codex", str(self.executable))
        deadline, result = time.monotonic() + 3600, {"status": "running"}
        with patch.object(scheduler, "slice_components", return_value=components), \
             patch.object(scheduler, "load", side_effect=load), \
             patch.object(auto.implementation.review, "ensure_models"), \
             patch.object(slice_review.repository_review, "ensure_models"), \
             patch.object(scheduler.review, "ensure_models"), \
             patch.object(scheduler.assessment.review, "ensure_models"):
            while time.monotonic() < deadline:
                result = scheduler.step(*args)
                if (result.get("status") in {"completed", "blocked"}
                        or (getattr(self, "add_later", False) and result.get("status") == "verified")):
                    break
                time.sleep(.1)
        self.assertEqual("verified" if getattr(self, "add_later", False) else "completed", result["status"], result)
        events = workflow.history(self.run / "api")
        gaps = [event for _, _, event in events if event.get("slice_plan_gap_recovery_path")]
        self.assertEqual(1, len(gaps))
        recovery = json.loads(Path(gaps[0]["slice_plan_gap_recovery_path"]).read_text())
        self.assertEqual({"fix.added": ["a", "b"]}, recovery["criterion_slices"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        if getattr(self, "add_later", False):
            recovery_path = Path(gaps[0]["slice_plan_gap_recovery_path"])
            recovery_bytes = recovery_path.read_bytes()
            audited = workflow.validate_history(self.contract, "api")
            next_criterion = copy.deepcopy(criterion)
            next_criterion.update(id="fix.later", requirement="Another later approved behavior")
            later = {**approval, "previous_amendment_sha256": first_amendment["sha256"],
                     "previous_states": {"api": {"path": audited["state_path"], "sha256": audited["state_sha256"],
                                                   "history_sha256": audited["history_sha256"]}},
                     "approved_at": datetime.now(timezone.utc).isoformat(), "criteria": [next_criterion]}
            workflow.register_fix_amendment(self.contract, later)
            self.assertEqual(recovery_bytes, recovery_path.read_bytes())
            self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_unaffected_author_can_recheck_without_editing_source(self):
        self.leave_b_unchanged = True
        self.test_new_requirement_repairs_and_completes_with_independent_evidence()
        self.assertEqual("b1\n", (self.repo / "b.txt").read_text())

    def test_later_amendment_preserves_earlier_recovery_history(self):
        self.add_later = True
        self.test_new_requirement_repairs_and_completes_with_independent_evidence()


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(SlicedAmendmentGapRealTests(name) for name in (
        "test_new_requirement_repairs_and_completes_with_independent_evidence",
        "test_unaffected_author_can_recheck_without_editing_source",
        "test_later_amendment_preserves_earlier_recovery_history"))
