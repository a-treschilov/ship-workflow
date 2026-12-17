"""Bind independent whole-repository check attribution to real accepted slices."""

import importlib.util
import json
from pathlib import Path
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from test_autonomous_slice_implementation import (AutonomousSliceImplementationTests, auto, slice_accept,
                                                   slice_checks, slice_review, workflow)


def load(name):
    spec = importlib.util.spec_from_file_location("ship_test_failed_attribution_" + name,
                                                  Path(__file__).resolve().parents[2] / "lib" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


integration, gates, review = (load(name) for name in ("autonomous_slice_integration", "autonomous_gates", "autonomous_review"))
attribution = load("slice_failed_check_attribution")
proof = load("slice_failed_check_proof")
schedule = load("autonomous_schedule")


class SliceFailedAttributionTests(AutonomousSliceImplementationTests):
    def prepare_run(self, **kwargs):
        if getattr(self, "fail_early", False):
            marker = self.project / "whole-repo-pre-review"
            kwargs["check_code"] = ("import pathlib,sys; p=pathlib.Path(" + repr(str(marker)) + "); "
                                    "print('a.txt produced wrong output' if p.exists() else 'slice ok'); "
                                    "sys.exit(4 if p.exists() else 0)")
        return super().prepare_run(**{**kwargs, "gate_code": "print('a.txt produced wrong output'); raise SystemExit(4)",
                                      "full_repair_policy": True})

    def prepare_integrated(self):
        reviewer = self.executable.read_text()
        second_args = self.prepare_second_slice()
        self.assertEqual("implemented", self.run_step(auto, second_args)["status"])
        self.assertEqual("pre-review-passed", self.run_step(slice_checks, (self.project, self.contract, "api", "b"))["status"])
        body = json.loads(Path(self.slice_review("b", ["b.txt"], 1)).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        self.executable.write_text(reviewer)
        self.assertEqual("reviewed", self.run_step(slice_review, second_args)["status"])
        self.assertEqual("accepted", slice_accept.advance(self.project, self.contract, "api", "b")["status"])
        self.assertEqual("implemented", integration.advance(self.project, self.contract, "api")["status"])
        return reviewer

    def install_attributor(self, check_id):
        role = self.project / ".codex/agents/plan-checker.toml"
        role.write_text('name = "plan-checker"\ndeveloper_instructions = "Inspect independently"\n')
        self.executable.write_text('''#!{python}
import json,sys
prompt=sys.stdin.read(); ctx=json.loads(prompt.split("Inputs (JSON):\\n",1)[1])
check_id={check_id!r}; log=ctx["failure_logs"][check_id]
answer={{"checks":[{{"check_id":check_id,"status":"attributed","paths":["a.txt"],
                   "assertion":"The failure identifies this source","sites":[log,"a.txt"]}}]}}
for event in [{{"type":"thread.started","thread_id":"independent-checker"}},
              {{"type":"item.completed","item":{{"type":"agent_message","text":json.dumps(answer)}}}},
              {{"type":"turn.completed","usage":{{}}}}]: print(json.dumps(event))
'''.format(python=sys.executable, check_id=check_id))

    def run_attribution(self, kind):
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        until, result = time.monotonic() + 180, {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < until:
            result = attribution.advance(*args, kind=kind, verify_models=False)
            time.sleep(.05)
        return result

    def test_independent_gate_attribution_binds_failure_and_original_writer(self):
        reviewer = self.prepare_integrated()
        self.assertEqual("pre-review-passed", self.run_step(gates, (self.project, self.contract, "api"), kind="pre-review")["status"])
        body = json.loads(Path(self.repo_review(1)).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        self.executable.write_text(reviewer)
        self.assertEqual("reviewed", self.run_step(review, (self.project, self.contract, "api", "codex", str(self.executable)))["status"])
        def fail_before_intent(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            request = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
                       "stdin_sha256": None, "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(request))
            (directory / (identifier + "-worker-stderr")).write_text("failed before intent")
            return None
        with patch.object(gates.journal, "start_worker", side_effect=fail_before_intent):
            retired = gates.advance(self.project, self.contract, "api")
        self.assertEqual("running", retired["status"], retired)
        failed = self.run_step(gates, (self.project, self.contract, "api"))
        self.assertEqual("failed", failed["phase_status"], failed)
        self.assertTrue(failed["phase_id"].endswith("-retry-1"))
        self.install_attributor("gate.tests")
        result = self.run_attribution("gates")
        self.assertEqual("attributed", result["status"], result)
        self.assertEqual(["a"], result["routing"]["edited_slices"])
        self.assertEqual(["b"], result["routing"]["dependent_slices"])
        record = json.loads(Path(result["attribution_path"]).read_text())
        self.assertEqual("independent-checker", record["checker_agent_id"])
        self.assertEqual("author-a", record["slice_states"]["a"]["author_agent_id"])
        self.assertIn(failed["evidence_paths"]["gate.tests"], record["artifact_hashes"])
        self.assertIn(str(self.run / "operations" / (retired["phase_id"] + "-worker-stderr")), record["artifact_hashes"])
        self.assertEqual(record, proof.verify(self.contract, "api", result["attribution_path"],
                                              result["attribution_sha256"], attribution=attribution))
        source = self.repo / "a.txt"
        original = source.read_text()
        source.write_text("subsequent scoped edit\n")
        self.assertEqual(record, proof.verify(self.contract, "api", result["attribution_path"],
                                              result["attribution_sha256"], attribution=attribution))
        source.write_text(original)
        value = workflow.contract(self.contract)
        ordinary_load = schedule.load
        def load_attribution(name):
            return attribution if name == "slice_failed_check_attribution" else ordinary_load(name)
        with patch.object(schedule, "load", side_effect=load_attribution), \
             patch.object(attribution.review, "ensure_models"):
            scheduled = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable),
                                       datetime.now(timezone.utc) + timedelta(seconds=90))
        self.assertEqual("blocked", scheduled["status"], scheduled)
        self.assertEqual(result["attribution_path"], scheduled["attribution_path"])
        self.assertEqual("slice-check-attribution", scheduled["stage"])
        self.assertEqual(result, self.run_attribution("gates"))
        evidence = json.loads(Path(failed["evidence_paths"]["gate.tests"]).read_text())
        execution = json.loads(Path(evidence["execution_record"]).read_text())
        log = Path(execution["log"])
        log.write_text(log.read_text() + "changed")
        with self.assertRaises(ValueError):
            proof.verify(self.contract, "api", result["attribution_path"], result["attribution_sha256"], attribution=attribution)
        with self.assertRaises(ValueError):
            self.run_attribution("gates")

    def test_independent_pre_review_attribution_binds_failure_and_original_writer(self):
        self.fail_early = True
        self.prepare_integrated()
        (self.project / "whole-repo-pre-review").touch()
        failed = self.run_step(gates, (self.project, self.contract, "api"), kind="pre-review")
        self.assertEqual("failed", failed["phase_status"], failed)
        self.install_attributor("early.tests")
        result = self.run_attribution("pre-review")
        self.assertEqual("attributed", result["status"], result)
        self.assertEqual(["a"], result["routing"]["edited_slices"])
        self.assertEqual(["b"], result["routing"]["dependent_slices"])
        record = json.loads(Path(result["attribution_path"]).read_text())
        self.assertEqual("author-a", record["slice_states"]["a"]["author_agent_id"])
        self.assertIn(failed["evidence_paths"]["early.tests"], record["artifact_hashes"])
        self.assertEqual(record, proof.verify(self.contract, "api", result["attribution_path"],
                                              result["attribution_sha256"], attribution=attribution))

    def run_step(self, module, args, **kwargs):
        result = module.advance(*args, **kwargs)
        deadline = time.monotonic() + 180
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.05)
            result = module.advance(*args, **kwargs)
        return result


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceFailedAttributionTests("test_independent_gate_attribution_binds_failure_and_original_writer"),
                               SliceFailedAttributionTests("test_independent_pre_review_attribution_binds_failure_and_original_writer")])
