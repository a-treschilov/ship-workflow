"""A new slice review finding during plan-gap work is repaired by the original author."""

import unittest
from test_autonomous_repair import repair_script
from test_sliced_plan_gap_coordinator_real import SlicedPlanGapCoordinatorRealTests, gap_host_script
from lifecycle_context import workflow


def finding_host_script():
    code = gap_host_script()
    repair = "\n".join(repair_script("author-a").replace("source.txt", "a.txt").splitlines()[1:])
    repair = repair.replace("prompt = sys.stdin.read()", "prompt = _repair_prompt", 1)
    anchor = 'bound=json.loads(prompt.splitlines()[1])\n'
    insertion = ('if prompt.startswith("Bound slice review repair inputs"):\n'
                 ' _repair_prompt=prompt\n exec(' + repr(repair) + ')\n sys.exit(0)\n')
    assert anchor in code
    code = code.replace(anchor, anchor + insertion, 1)
    code = code.replace('(pathlib.Path(bound["repo_path"])/"a.txt").read_text()!="a2\\n"',
                        '(pathlib.Path(bound["repo_path"])/"a.txt").read_text() not in ("a2\\n","fixed\\n")', 1)
    marker = ' answer=json.dumps({"review":body,"static_evidence":[]})\n'
    assert marker in code
    replacement = ''' extra=[]
 if item=="a":
  actual=(pathlib.Path(bound["repo_path"])/"a.txt").read_text()
  if actual=="a2\\n":
   body["findings"]=[{"id":"api-1","file":"a.txt","line":1,"severity":"Warning","status":"new",
    "category":"Logic","description":"wrong output","recommendation":"fix result","failure_scenario":"wrong result",
    "verification_expectation":"inspect correction","criterion_ids":["fix.ac-1"],"verification_kind":"static"}]
  elif actual=="fixed\\n":
   body["dispositions"]=[{"id":"api-1","status":"resolved","reason":"inspected correction",
                           "evidence_paths":["evidence:inspection-1"]}]
   extra=[{"id":"inspection-1","finding_id":"api-1","assertion":"corrected source is present",
           "sites":["a.txt"],"environment":"fixture","data_scope":"original case"}]
 answer=json.dumps({"review":body,"static_evidence":extra})
'''
    return code.replace(marker, replacement, 1)


class SlicedPlanGapSliceReviewRealTests(SlicedPlanGapCoordinatorRealTests):
    def test_plan_gap_slice_review_finding_is_repaired_and_run_completes(self):
        self.host_code = finding_host_script
        self.test_checker_gap_reopens_contributors_and_rechecks_to_completion()
        self.assertEqual(1, workflow.history(self.run / "api/slices/a")[-1][2]["review_fix_count"])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SlicedPlanGapSliceReviewRealTests("test_plan_gap_slice_review_finding_is_repaired_and_run_completes")])
