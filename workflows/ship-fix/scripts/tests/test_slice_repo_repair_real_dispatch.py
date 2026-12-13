"""Exercise the original author operation after a whole-repository review."""

import importlib.util
import hashlib
import json
from pathlib import Path
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from test_autonomous_slice_implementation import (AutonomousSliceImplementationTests, auto, slice_accept,
                                                   slice_checks, slice_review, workflow)


def load(name):
    path = Path(__file__).resolve().parents[2] / "lib" / (name + ".py")
    spec = importlib.util.spec_from_file_location("ship_test_repo_integration_" + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


integration = load("autonomous_slice_integration")
gates = load("autonomous_gates")
review = load("autonomous_review")
dispatch = load("slice_repo_repair_dispatch")
checkpoint = load("slice_repo_repair_checkpoint")
recovery = load("slice_repo_repair_recovery")
reservation = load("slice_repo_repair_reservation")
coordinator = load("autonomous_slice_repo_repair")
schedule = load("autonomous_schedule")


class SliceRepoRealDispatchTests(AutonomousSliceImplementationTests):
    def prepare_run(self, **kwargs):
        options = {**kwargs, "full_repair_policy": True}
        if getattr(self, "verify_completion", False):
            options.update(checker=True, gate_code="print('gate passed')")
        return super().prepare_run(**options)

    def exercise_repo_recovery(self, *, automatic=False, retry_once=False, slice_followup=False, complete=False, multiple=False):
        self.verify_completion = complete
        reviewer_script = self.executable.read_text()
        second_args = self.prepare_second_slice()
        second = self.run_step(auto, second_args)
        self.assertEqual("implemented", second["status"], second)
        self.assertEqual("pre-review-passed", self.run_step(slice_checks, (self.project, self.contract, "api", "b"))["status"])
        body = json.loads(Path(self.slice_review("b", ["b.txt"], 1)).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        self.executable.write_text(reviewer_script)
        self.assertEqual("reviewed", self.run_step(slice_review, second_args)["status"])
        self.assertEqual("accepted", slice_accept.advance(self.project, self.contract, "api", "b")["status"])
        self.assertEqual("implemented", integration.advance(self.project, self.contract, "api")["status"])
        result = gates.advance(self.project, self.contract, "api", kind="pre-review")
        until = time.monotonic() + (900 if getattr(self, "static_dependency_test", False) else 180)
        while result["status"] in {"running", "uncertain"} and time.monotonic() < until:
            time.sleep(.1)
            result = gates.advance(self.project, self.contract, "api", kind="pre-review")
        self.assertEqual("pre-review-passed", result["status"], result)
        finding = {"id": "api-1", "file": "a.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "wrong output", "verification_expectation": "inspect source",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "static"}
        repo_findings = [finding]
        if multiple:
            repo_findings.append({**finding, "id": "api-2", "file": "b.txt", "description": "second wrong output"})
        body = json.loads(Path(self.repo_review(1, findings=repo_findings)).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        result = self.run_step(review, (self.project, self.contract, "api", "codex", str(self.executable)))
        self.assertEqual("needs-fix", result["status"], result)
        reserved = reservation.reserve(self.contract, "api", workflow=workflow, journal=workflow._load_internal("operation_journal"))
        self.assertEqual("reserved", reserved["status"])
        self.assertEqual(1, workflow.review_budget_status(self.contract, "api")["reserved_passes"])
        with self.assertRaisesRegex(ValueError, "reserves this repository"):
            auto.phase.helper(self.project, self.contract, "competing-author", "phase-start",
                              {"phase": "review-fix", "repo": "api", "action": "review-fix"})
        script = '''#!{python}
import json,pathlib,subprocess,sys
prompt=sys.stdin.read()
bound=json.loads(prompt.splitlines()[0].split("=",1)[1])
task_path=prompt.split("Use the assigned task ",1)[1].split(" to repair",1)[0]
task=json.loads(pathlib.Path(task_path).read_text())
helper=".agents/workflows/ship-fix/scripts/ship_artifacts.py"
def call(*args):
 return subprocess.run([sys.executable,"-I","-B",helper,"--task",task_path,*args],check=True,capture_output=True,text=True).stdout.strip()
call("begin-edit","a.txt")
(pathlib.Path(task["repo_path"])/"a.txt").write_text("a-fixed\\n")
call("scope-check")
call("run","finding-proof","--",sys.executable,"-c","from pathlib import Path; assert Path('a.txt').read_text().strip() == 'a-fixed'")
call("record","finding-proof","--claim","api-1=The output was corrected","--environment","fixture","--data-scope","original case")
evidence=pathlib.Path(task["evidence_dir"]); evidence.mkdir(parents=True,exist_ok=True)
applied_input=evidence/"applied-input.json"
applied_input.write_text(json.dumps({{"applied":[{{"id":"api-1","verified":"checked corrected source","runs":["finding-proof"]}}],"failed":[],"skipped":[]}}))
applied=call("applied",str(applied_input)).split("applied: ",1)[1]
draft=evidence/"draft.json"
draft.write_text(json.dumps({{"task":"repair","decisions":[],"invariants":[],"files":[],"pitfalls":[],"verify":[],"do_not_touch":[],"open_items":[]}}))
answer=json.dumps({{"status":"done","applied":applied,"capsule":str(draft)}})
for event in [{{"type":"thread.started","thread_id":"author-a"}},{{"type":"item.completed","item":{{"type":"agent_message","text":answer}}}},{{"type":"turn.completed","usage":{{}}}}]: print(json.dumps(event))
'''.format(python=sys.executable)
        if multiple:
            script = '''#!{python}
import json,pathlib,subprocess,sys
prompt=sys.stdin.read()
bound=json.loads(prompt.splitlines()[0].split("=",1)[1]); item=bound["slice_id"]
task_path=prompt.split("Use the assigned task ",1)[1].split(" to repair",1)[0]
task=json.loads(pathlib.Path(task_path).read_text()); helper=".agents/workflows/ship-fix/scripts/ship_artifacts.py"
def call_for(path,*args):
 return subprocess.run([sys.executable,"-I","-B",helper,"--task",path,*args],check=True,capture_output=True,text=True).stdout.strip()
def call(*args): return call_for(task_path,*args)
filename=item+".txt"; finding="api-1" if item=="a" else "api-2"
call("begin-edit",filename); (pathlib.Path(task["repo_path"])/filename).write_text(item+"-fixed\\n"); call("scope-check")
call("run","finding-proof","--",sys.executable,"-c","from pathlib import Path; assert Path("+repr(filename)+").read_text().strip()=="+repr(item+"-fixed"))
call("record","finding-proof","--claim",finding+"=Corrected source checked","--environment","fixture","--data-scope","original case")
evidence=pathlib.Path(task["evidence_dir"]); evidence.mkdir(parents=True,exist_ok=True)
other="api-2" if item=="a" else "api-1"
applied_input=evidence/"applied-input.json"; applied_input.write_text(json.dumps({{"applied":[{{"id":finding,"verified":"checked","runs":["finding-proof"]}}],"failed":[],"skipped":[{{"id":other,"reason":"assigned to another slice"}}]}}))
applied=call("applied",str(applied_input)).split("applied: ",1)[1]
draft=evidence/"draft.json"; draft.write_text(json.dumps({{"task":"repair","decisions":[],"invariants":[],"files":[],"pitfalls":[],"verify":[],"do_not_touch":[],"open_items":[]}}))
answer={{"status":"done","applied":applied,"capsule":str(draft)}}
markers=[line for line in prompt.splitlines() if line.startswith("SLICE_REPO_FINAL_REFRESH=")]
if markers:
 context=json.loads(markers[0].split("=",1)[1]); verify_task=context["task_path"]
 refused=subprocess.run([sys.executable,"-I","-B",helper,"--task",verify_task,"begin-edit",filename],capture_output=True,text=True)
 assert refused.returncode != 0
 for part,identifier in (("a","api-1"),("b","api-2")):
  name="final-"+part
  call_for(verify_task,"run",name,"--",sys.executable,"-c","from pathlib import Path; assert Path("+repr(part+".txt")+").read_text().strip()=="+repr(part+"-fixed"))
  call_for(verify_task,"record",name,"--claim",identifier+"=Final source checked","--environment","fixture","--data-scope","original case")
 target=pathlib.Path(context["evidence_dir"])/"final-applied-input.json"
 target.write_text(json.dumps({{"applied":[{{"id":"api-1","verified":"checked a","runs":["final-a"]}},{{"id":"api-2","verified":"checked b","runs":["final-b"]}}],"failed":[],"skipped":[]}}))
 answer["repo_final_applied"]=call_for(verify_task,"applied",str(target)).split("applied: ",1)[1]
for event in [{{"type":"thread.started","thread_id":"author-"+item}},{{"type":"item.completed","item":{{"type":"agent_message","text":json.dumps(answer)}}}},{{"type":"turn.completed","usage":{{}}}}]: print(json.dumps(event))
'''.format(python=sys.executable)
        if complete:
            script = script.replace('"--data-scope","original case"', '"--data-scope","null"')
        if retry_once:
            marker = self.project / "first-integration-attempt"
            injection = ('marker=pathlib.Path(' + repr(str(marker)) + ')\n'
                'if not marker.exists():\n marker.touch()\n'
                + (' call("begin-edit","a.txt")\n (pathlib.Path(task["repo_path"])/"a.txt").write_text("partial\\n")\n'
                   if retry_once == "partial" else
                   ' (pathlib.Path(task["repo_path"])/"a-new.txt").unlink()\n'
                   if retry_once in {"deleted", "completed-deleted"} else
                   ' (pathlib.Path(task["repo_path"])/"a-new.txt").write_text("partial new\\n")\n'
                   if retry_once in {"unregistered", "unregistered-twice", "completed-unregistered", "scope-then-technical"} else '') +
                ' for event in [{"type":"thread.started","thread_id":"author-a"},'
                '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                ' sys.exit(0)\n'
                'assert "REPAIR_RETRY_JSON=" in prompt\n'
                + ('assert (pathlib.Path(task["repo_path"])/"a.txt").read_text()=="partial\\n"\n'
                   if retry_once == "partial" else
                   'assert not (pathlib.Path(task["repo_path"])/"a-new.txt").exists()\n'
                   'call("adopt-edit","a-new.txt")\n' if retry_once in {"deleted", "completed-deleted"} else
                   'assert (pathlib.Path(task["repo_path"])/"a-new.txt").read_text()=="partial new\\n"\n'
                   'adoption=subprocess.run([sys.executable,"-I","-B",helper,"--task",task_path,"adopt-edit","a-new.txt"],capture_output=True,text=True)\n'
                   'if adoption.returncode: print(adoption.stderr,file=sys.stderr); sys.exit(1)\n' if retry_once in {"unregistered", "completed-unregistered"} else ''))
            if retry_once in {"completed-unregistered", "scope-then-technical", "completed-deleted"}:
                injection = injection.replace(
                    ' for event in [{"type":"thread.started"',
                    ' evidence=pathlib.Path(task["evidence_dir"]); evidence.mkdir(parents=True,exist_ok=True)\n'
                    ' draft=evidence/"first-draft.json"; draft.write_text("{}")\n'
                    ' applied=pathlib.Path(task["round_dir"])/"round-1-applied.json"\n'
                    ' answer=json.dumps({"status":"done","applied":str(applied),"capsule":str(draft)})\n'
                    ' for event in [{"type":"thread.started"', 1).replace('"text":"not json"', '"text":answer', 1)
            if retry_once in {"unregistered-twice", "scope-then-technical"}:
                second_marker = self.project / "second-integration-attempt"
                injection += ('second_marker=pathlib.Path(' + repr(str(second_marker)) + ')\n'
                    'if not second_marker.exists():\n second_marker.touch()\n'
                    ' adoption=subprocess.run([sys.executable,"-I","-B",helper,"--task",task_path,"adopt-edit","a-new.txt"],capture_output=True,text=True)\n'
                    ' if adoption.returncode: print(adoption.stderr,file=sys.stderr); sys.exit(1)\n'
                    ' (pathlib.Path(task["repo_path"])/"a-new.txt").write_text("recognized\\n")\n'
                    ' for event in [{"type":"thread.started","thread_id":"author-a"},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                    ' sys.exit(0)\n'
                    'assert (pathlib.Path(task["repo_path"])/"a-new.txt").read_text()=="recognized\\n"\n'
                    'call("begin-edit","a-new.txt")\n')
            if multiple and retry_once == "unregistered":
                injection = ('marker=pathlib.Path(' + repr(str(marker)) + ')\n'
                    'if item=="a" and not marker.exists():\n marker.touch()\n'
                    ' (pathlib.Path(task["repo_path"])/"a-new.txt").write_text("partial new\\n")\n'
                    ' for event in [{"type":"thread.started","thread_id":"author-a"},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                    ' sys.exit(0)\n'
                    'if item=="a":\n'
                    ' assert "REPAIR_RETRY_JSON=" in prompt\n'
                    ' assert (pathlib.Path(task["repo_path"])/"a-new.txt").read_text()=="partial new\\n"\n'
                    ' call("adopt-edit","a-new.txt")\n')
                script = script.replace('call("begin-edit",filename);', injection + 'call("begin-edit",filename);', 1)
            else:
                script = script.replace('call("begin-edit","a.txt")\n', injection + 'call("begin-edit","a.txt")\n', 1)
        self.executable.write_text(script)
        args = (self.project, self.contract, "api", "a", "codex", str(self.executable))
        if automatic:
            deadline = time.monotonic() + 2400
            if slice_followup:
                from test_autonomous_repair import repair_script
                target = "b" if multiple else "a"
                followup_id = "api-3" if multiple else "api-2"
                followup_script = repair_script("author-" + target).replace("source.txt", target + ".txt").replace("api-1", followup_id)
                refresh_code = '''context=json.loads(next(line.split("=",1)[1] for line in prompt.splitlines() if line.startswith("SLICE_REPO_FINDING_REFRESH=")))
repo_task=context["task_path"]
def repo_call(*args):
 return subprocess.run([sys.executable,"-I","-B",helper,"--task",repo_task,*args],capture_output=True,text=True,check=True).stdout.strip()
refused=subprocess.run([sys.executable,"-I","-B",helper,"--task",repo_task,"begin-edit","a.txt"],capture_output=True,text=True)
assert refused.returncode != 0 and "cannot edit source" in refused.stderr
repo_call("run","repo-proof","--",sys.executable,"-c","from pathlib import Path; assert Path('a.txt').read_text().strip() == 'fixed'")
repo_call("record","repo-proof","--claim","api-1=Original repo finding remains fixed","--environment","fixture","--data-scope","original case")
repo_input=pathlib.Path(context["evidence_dir"])/"repo-applied-input.json"
repo_input.write_text(json.dumps({"applied":[{"id":"api-1","verified":"checked final source","runs":["repo-proof"]}],"failed":[],"skipped":[]}))
repo_applied=repo_call("applied",str(repo_input)).split("applied: ",1)[1]
'''
                if multiple:
                    refresh_code = """context=json.loads(next(line.split("=",1)[1] for line in prompt.splitlines() if line.startswith("SLICE_REPO_FINDING_REFRESH=")))
repo_task=context["task_path"]
def repo_call(*args):
 return subprocess.run([sys.executable,"-I","-B",helper,"--task",repo_task,*args],capture_output=True,text=True,check=True).stdout.strip()
refused=subprocess.run([sys.executable,"-I","-B",helper,"--task",repo_task,"begin-edit","b.txt"],capture_output=True,text=True)
assert refused.returncode != 0
for part,identifier,expected in (("a","api-1","a-fixed"),("b","api-2","fixed")):
 name="final-"+part
 repo_call("run",name,"--",sys.executable,"-c","from pathlib import Path; assert Path("+repr(part+".txt")+").read_text().strip()=="+repr(expected))
 repo_call("record",name,"--claim",identifier+"=Final source checked","--environment","fixture","--data-scope","original case")
repo_input=pathlib.Path(context["evidence_dir"])/"repo-applied-input.json"
repo_input.write_text(json.dumps({"applied":[{"id":"api-1","verified":"checked a","runs":["final-a"]},{"id":"api-2","verified":"checked b","runs":["final-b"]}],"failed":[],"skipped":[]}))
repo_applied=repo_call("applied",str(repo_input)).split("applied: ",1)[1]
"""
                followup_script = followup_script.replace('answer = json.dumps(', refresh_code + 'answer = json.dumps(', 1)
                followup_script = followup_script.replace('"capsule":str(draft)', '"capsule":str(draft), "repo_applied":repo_applied', 1)
                finding = {"id": followup_id, "file": target + ".txt", "line": 1, "severity": "Warning", "status": "new",
                           "category": "Logic", "description": "additional issue", "recommendation": "correct it",
                           "failure_scenario": "additional case fails", "verification_expectation": "inspect source",
                           "criterion_ids": ["fix.ac-1"], "verification_kind": "static"}
            original_load = schedule.load
            module = SimpleNamespace(advance=lambda *args, **kwargs: coordinator.advance(*args, verify_models=False))
            followup_checked = False
            def load_component(name):
                return module if name == "autonomous_slice_repo_repair" else original_load(name)
            with patch.object(schedule, "load", side_effect=load_component):
                while time.monotonic() < deadline:
                    a_state = workflow.history(self.run / "api/slices/a")[-1][2]
                    b_state = workflow.history(self.run / "api/slices/b")[-1][2]
                    if (multiple and a_state["status"] == "accepted" and a_state["latest_review_round"] == 2
                            and b_state["status"] == "accepted" and b_state["latest_review_round"] == 1
                            and self.executable.read_text() != script):
                        self.executable.write_text(script)
                    followup_state = b_state if multiple else a_state
                    if slice_followup and not followup_checked and followup_state["status"] == "accepted" and followup_state["latest_review_round"] == 3:
                        self.assertEqual(1, followup_state["review_fix_count"])
                        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", target, strict=True)["status"])
                        marker = Path(reserved["path"])
                        original_marker = marker.read_bytes()
                        marker.write_text("{}")
                        with self.assertRaises(ValueError):
                            workflow.audit_slice_history(self.contract, "api", target, strict=True)
                        marker.write_bytes(original_marker)
                        followup_checked = True
                    for identifier in ("a", "b"):
                        latest = workflow.history(self.run / "api/slices" / identifier)[-1][2]
                        if slice_followup and identifier == target and latest["status"] == "needs-fix":
                            if self.executable.read_text() != followup_script:
                                self.executable.write_text(followup_script)
                            break
                        if latest["status"] == "pre-review-passed":
                            number = latest["latest_review_round"] + 1
                            first_issue = slice_followup and identifier == target and number == 2
                            resolved = slice_followup and identifier == target and number == 3
                            dispositions = ([{"id": followup_id, "status": "resolved", "reason": "correction inspected",
                                              "evidence_paths": ["evidence:inspection-2"]}] if resolved else [])
                            body = json.loads(Path(self.slice_review(identifier, latest["touched"], number,
                                findings=[finding] if first_issue else [], dispositions=dispositions,
                                source=latest["source_manifest"])).read_text())
                            extra = ([{"id": "inspection-2", "finding_id": followup_id, "assertion": "corrected source checked",
                                       "sites": [target + ".txt:1"], "environment": "source inspection", "data_scope": "original case"}]
                                     if resolved else [])
                            self.response.write_text(json.dumps({"review": body, "static_evidence": extra}))
                            if self.executable.read_text() != reviewer_script:
                                self.executable.write_text(reviewer_script)
                            break
                    value = schedule.workflow.contract(self.contract)
                    outcome = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable),
                                             datetime.now(timezone.utc) + timedelta(days=1))
                    if outcome["status"] == "edited-unverified" and "slice_id" not in outcome:
                        break
                    if outcome["status"] == "blocked":
                        diagnostics = [(path.name, path.read_text(errors="replace")) for path in
                                       (self.run / "operations").glob("auto-slice-repo-repair-*-stderr")]
                        self.fail((outcome, diagnostics))
                    if outcome["status"] in {"running", "uncertain"}:
                        time.sleep(.1)
                else:
                    self.fail(("Coordinator did not complete the repository recovery", outcome,
                               workflow.history(self.run / "api/slices/a")[-1][2]["status"],
                               workflow.history(self.run / "api/slices/b")[-1][2]["status"],
                               [path.name for path in (self.run / "operations").glob("auto-slice-repo-repair-*-task.json")]))
            self.assertEqual(1, workflow.history(self.run / "api")[-1][2]["review_fix_count"])
            if slice_followup:
                self.assertTrue(followup_checked)
            self.assertEqual({"a", "b"}, workflow.accepted_slices(self.contract, "api", {"a", "b"}))
            self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
            with patch.object(schedule.review, "ensure_models"):
                while time.monotonic() < deadline:
                    latest = workflow.history(self.run / "api")[-1][2]
                    if latest["status"] == "pre-review-passed":
                        identifiers = [("api-1", "a.txt:1")] + ([("api-2", "b.txt:1")] if multiple else [])
                        dispositions = [{"id": identifier, "status": "resolved", "reason": "corrected output inspected",
                                         "evidence_paths": ["evidence:inspection-" + str(index)]}
                                        for index, (identifier, _) in enumerate(identifiers, 1)]
                        body = json.loads(Path(self.repo_review(2, dispositions=dispositions,
                                                               scope=latest.get("scope_path"))).read_text())
                        observations = [{"id": "inspection-" + str(index), "finding_id": identifier,
                            "assertion": "corrected source checked", "sites": [site], "environment": "source inspection",
                            "data_scope": "original case"} for index, (identifier, site) in enumerate(identifiers, 1)]
                        self.response.write_text(json.dumps({"review": body, "static_evidence": observations}))
                    outcome = schedule._step(self.project, Path(self.contract), schedule.workflow.contract(self.contract),
                                             "codex", str(self.executable), datetime.now(timezone.utc) + timedelta(days=1))
                    if outcome["status"] == "reviewed":
                        break
                    self.assertNotEqual("blocked", outcome["status"], outcome)
                    if outcome["status"] in {"running", "uncertain"}:
                        time.sleep(.1)
                else:
                    self.fail("Repository did not reach a fresh review")
            latest = workflow.history(self.run / "api")[-1][2]
            self.assertEqual(("reviewed", 2, 1), (latest["status"], latest["latest_review_round"], latest["review_fix_count"]))
            if multiple:
                repair = next(row[2] for row in workflow.history(self.run / "api/slices/b")
                              if row[2].get("action") == "integration-fix" and row[2]["status"] == "edited-unverified")
                evidence = Path(repair["repo_final_refresh_applied_path"])
                original_evidence = evidence.read_bytes()
                evidence.write_text("{}")
                with self.assertRaises(ValueError):
                    workflow.validate_history(self.contract, "api")
                evidence.write_bytes(original_evidence)
            if slice_followup:
                repair = next(row[2] for row in workflow.history(self.run / "api/slices" / target)
                              if row[2].get("action") == "review-fix" and row[2]["status"] == "edited-unverified")
                evidence = Path(repair["repo_finding_refresh_applied_path"])
                original_evidence = evidence.read_bytes()
                evidence.write_text("{}")
                with self.assertRaises(ValueError):
                    workflow.validate_history(self.contract, "api")
                evidence.write_bytes(original_evidence)
            if complete:
                assessment = {"assessment": {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1",
                    "implementation": "met", "verification": "verified", "reason": "inspected both parts",
                    "evidence_paths": ["evidence:inspection-3"]}]}, "static_evidence": [{"id": "inspection-3",
                    "criterion_id": "fix.ac-1", "assertion": "both parts satisfy the requirement", "sites": ["a.txt", "b.txt"],
                    "environment": "fixture", "data_scope": "null"}]}
                with patch.object(schedule.assessment.review, "ensure_models"):
                    while time.monotonic() < deadline:
                        current = workflow.history(self.run / "api")[-1][2]["status"]
                        if current == "gates-passed":
                            self.response.write_text(json.dumps(assessment))
                        outcome = schedule._step(self.project, Path(self.contract), schedule.workflow.contract(self.contract),
                                                 "codex", str(self.executable), datetime.now(timezone.utc) + timedelta(days=1))
                        if outcome["status"] == "completed":
                            break
                        self.assertNotEqual("blocked", outcome["status"], outcome)
                        if outcome["status"] in {"running", "uncertain"}:
                            time.sleep(.1)
                    else:
                        self.fail("Repository did not complete its verified run")
                self.assertEqual("verified", workflow.history(self.run / "api")[-1][2]["status"])
                self.assertTrue(Path(outcome["certificate_path"]).is_file())
            if retry_once:
                tasks = list((self.run / "operations").glob("auto-slice-repo-repair-*-task.json"))
                self.assertEqual((3 if retry_once in {"unregistered-twice", "scope-then-technical"} else 2) + int(multiple), len(tasks))
                self.assertEqual(1, sum("-retry-1-task.json" in path.name for path in tasks))
            if retry_once == "partial":
                original = workflow.history(self.run / "api/slices/a")[0][2]
                baseline = json.loads(Path(original["base_manifest"]).read_text())
                self.assertEqual(hashlib.sha256(b"a0\n").hexdigest(), baseline["files"]["a.txt"]["sha256"])
                checkpoints = list((self.run / "api/slices/a/repo-review-repair").glob("*/partial-checkpoint.json"))
                self.assertEqual(1, len(checkpoints))
                saved = checkpoints[0].read_bytes()
                checkpoints[0].write_text("{}")
                with self.assertRaises(ValueError):
                    workflow.audit_slice_history(self.contract, "api", "a", strict=True)
                checkpoints[0].write_bytes(saved)
            return
        result = dispatch.advance(*args, verify_models=False)
        deadline = time.monotonic() + (900 if getattr(self, "static_dependency_test", False) else 180)
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.1)
            result = dispatch.advance(*args, verify_models=False)
        if result["status"] != "edited-unverified":
            stderr = self.run / "operations" / (result["phase_id"] + "-stderr")
            self.fail({"result": result, "stderr": stderr.read_text() if stderr.exists() else None})
        repair_phase_id = result["phase_id"]
        end = json.loads((self.run / "telemetry" / (result["phase_id"] + "-end.json")).read_text())
        self.assertEqual("passed", end["status"])
        self.assertEqual("author-a", end["agent_id"])
        self.assertEqual("a-fixed\n", (self.repo / "a.txt").read_text())
        self.assertEqual("needs-fix", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertEqual("edited-unverified", workflow.history(self.run / "api/slices/a")[-1][2]["status"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])
        checked = self.run_step(slice_checks, (self.project, self.contract, "api", "a"))
        self.assertEqual("pre-review-passed", checked["status"], checked)
        current = workflow.history(self.run / "api/slices/a")[-1][2]
        body = json.loads(Path(self.slice_review("a", ["a.txt"], 2, source=current["source_manifest"])).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        self.executable.write_text(reviewer_script)
        reviewed = self.run_step(slice_review, args)
        self.assertEqual("reviewed", reviewed["status"], reviewed)
        self.assertEqual("accepted", slice_accept.advance(self.project, self.contract, "api", "a")["status"])
        self.assertEqual({"a"}, workflow.accepted_slices(self.contract, "api", {"a", "b"}))
        self.assertEqual("needs-fix", workflow.history(self.run / "api")[-1][2]["status"])
        aligned = checkpoint.publish(self.contract, "api", "b", workflow=workflow, journal=workflow._load_internal("operation_journal"))
        self.assertEqual("dependency-recheck", aligned["record"]["mode"])
        result = slice_checks.advance(self.project, self.contract, "api", "b", integration_path=aligned["path"])
        deadline = time.monotonic() + (900 if getattr(self, "static_dependency_test", False) else 180)
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.1)
            result = slice_checks.advance(self.project, self.contract, "api", "b", integration_path=aligned["path"])
        self.assertEqual("pre-review-passed", result["status"], result)
        current = workflow.history(self.run / "api/slices/b")[-1][2]
        body = json.loads(Path(self.slice_review("b", ["b.txt"], 2, source=current["source_manifest"])).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        reviewed = self.run_step(slice_review, second_args)
        self.assertEqual("reviewed", reviewed["status"], reviewed)
        self.assertEqual("accepted", slice_accept.advance(self.project, self.contract, "api", "b")["status"])
        self.assertEqual({"a", "b"}, workflow.accepted_slices(self.contract, "api", {"a", "b"}))
        self.assertEqual("needs-fix", workflow.history(self.run / "api")[-1][2]["status"])
        result_path = self.run / "operations" / (repair_phase_id + "-result.json")
        original_result = result_path.read_bytes()
        result_path.write_text("{}")
        with self.assertRaises(ValueError):
            workflow.audit_slice_history(self.contract, "api", "a", strict=True)
        result_path.write_bytes(original_result)
        authored = next(row[2] for row in workflow.history(self.run / "api/slices/a")
                        if row[2].get("action") == "integration-fix" and row[2]["status"] == "edited-unverified")
        integration_checkpoint = json.loads(Path(authored["integration_path"]).read_text())
        repaired = recovery.advance(self.project, self.contract, "api", integration_checkpoint["authorization_path"],
            integration_checkpoint["authorization_sha256"], workflow=workflow,
            journal=workflow._load_internal("operation_journal"), helper=auto.implementation.review.helper)
        self.assertEqual("edited-unverified", repaired["status"], repaired)
        latest = workflow.history(self.run / "api")[-1][2]
        self.assertEqual(1, latest["review_fix_count"])
        self.assertEqual(reserved["path"], latest["slice_repo_reservation_path"])
        self.assertNotIn("reserved_passes", workflow.review_budget_status(self.contract, "api"))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        marker = Path(reserved["path"])
        original_reservation = marker.read_bytes()
        marker.write_text("{}")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        marker.write_bytes(original_reservation)

    def test_real_original_author_is_rejoined_and_partial_edits_remain_unverified(self):
        self.exercise_repo_recovery()

    def test_coordinator_repairs_and_rechecks_the_whole_repository(self):
        self.exercise_repo_recovery(automatic=True)

    def test_coordinator_retries_a_failed_unsubmitted_author_response(self):
        self.exercise_repo_recovery(automatic=True, retry_once=True)

    def test_coordinator_recovers_registered_partial_author_work(self):
        self.exercise_repo_recovery(automatic=True, retry_once="partial")

    def test_coordinator_repairs_a_new_slice_review_finding(self):
        self.exercise_repo_recovery(automatic=True, slice_followup=True)

    def test_coordinator_completes_verified_run_after_repo_repair(self):
        self.exercise_repo_recovery(automatic=True, complete=True)

    def test_coordinator_refreshes_evidence_after_multiple_slice_authors(self):
        self.exercise_repo_recovery(automatic=True, multiple=True)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoRealDispatchTests(
        "test_real_original_author_is_rejoined_and_partial_edits_remain_unverified")])
