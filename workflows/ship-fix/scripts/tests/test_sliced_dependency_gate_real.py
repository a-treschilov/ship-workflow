"""An affected dependent slice can repair a failed recheck without human input."""

import json
from pathlib import Path
import unittest

from test_sliced_plan_gap_coordinator_real import SlicedPlanGapCoordinatorRealTests, gap_host_script, workflow


def dependency_host():
    code = gap_host_script()
    code = code.replace('if prompt.startswith("Bound slice plan-gap repair inputs"):',
                        'if prompt.startswith(("Bound slice plan-gap repair inputs", "Bound slice gate repair inputs")):', 1)
    code = code.replace('"criterion_id":"fix.ac-1","part":"part "+item',
                        '"criterion_id":("fix.ac-1" if item=="a" else "fix.ac-2"),"part":"part "+item')
    begin = code.index('if prompt.startswith("Bound assessment inputs") and ')
    end = code.index('\nitem=bound["slice_id"]\nif prompt.startswith("Bound slice implementation inputs"):', begin)
    checker = '''if prompt.startswith("Bound assessment inputs"):
 incomplete=(pathlib.Path(bound["repo_path"])/"a.txt").read_text()!="a2\\n"
 rows=[]; evidence=[]
 for ident,filename in [("fix.ac-1","a.txt"),("fix.ac-2","b.txt")]:
  gap=incomplete and ident=="fix.ac-1"
  eid="inspection-"+ident[-1]
  rows.append({"criterion_id":ident,"implementation":"partial" if gap else "met","verification":"unverified" if gap else "verified","reason":"independent inspection","evidence_paths":[] if gap else ["evidence:"+eid]})
  if not gap: evidence.append({"id":eid,"criterion_id":ident,"assertion":"inspected","sites":[filename],"environment":"fixture","data_scope":"null"})
 answer=json.dumps({"assessment":{"requirements_match":True,"criteria":rows},"static_evidence":evidence})
 for e in [{"type":"thread.started","thread_id":"checker-repo"},{"type":"item.completed","item":{"type":"agent_message","text":answer}},{"type":"turn.completed","usage":{}}]: print(json.dumps(e))
 sys.exit(0)
'''
    return code[:begin] + checker + code[end:]


def dependency_check_code(slice_directory):
    return ("import json; from pathlib import Path; "
            "a=Path('a.txt').read_text(); b=Path('b.txt').read_text(); "
            f"states=sorted(Path({str(slice_directory)!r}).glob('state-*.json'), "
            "key=lambda p:int(p.stem.split('-')[-1])); "
            "accepted=bool(states) and json.loads(states[-1].read_text())['status']=='accepted'; "
            "assert not (accepted and a=='a2\\n' and b!='b2\\n'), 'dependency needs repair'")


class SlicedDependencyGateRealTests(SlicedPlanGapCoordinatorRealTests):
    def test_dependency_failed_check_resumes_its_author(self):
        second = {**self.c["criteria"][0], "id": "fix.ac-2", "kind": "static", "requirement": "dependent result"}
        self.c["criteria"].append(second)
        schedule = json.loads(Path(self.schedule).read_text())
        schedule["cross_slice_criteria"] = []
        schedule["slices"][1]["contributions"][0]["criterion_id"] = "fix.ac-2"
        Path(self.schedule).write_text(json.dumps(schedule))
        self.c["slice_schedules"]["api"]["sha256"] = workflow.sha(self.schedule)
        self.slice_check_code = dependency_check_code(self.run / "api/slices/a")
        self.host_code = dependency_host
        self.test_checker_gap_reopens_contributors_and_rechecks_to_completion()
        rows = workflow.history(self.run / "api/slices/b")
        self.assertTrue(any(event.get("action") == "gate-fix" for _, _, event in rows))
        self.assertEqual("b2\n", (self.repo / "b.txt").read_text())


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SlicedDependencyGateRealTests("test_dependency_failed_check_resumes_its_author")])
