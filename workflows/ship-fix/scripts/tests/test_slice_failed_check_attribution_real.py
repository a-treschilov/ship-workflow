"""Bind independent whole-repository check attribution to real accepted slices."""

import importlib.util
import json
from concurrent.futures import ThreadPoolExecutor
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
authorization = load("slice_failed_check_authorization")
reservation = load("slice_failed_check_reservation")
checkpoint = load("slice_failed_check_checkpoint")
dispatch = load("slice_failed_check_dispatch")
schedule = load("autonomous_schedule")


class SliceFailedAttributionTests(AutonomousSliceImplementationTests):
    def prepare_run(self, **kwargs):
        if getattr(self, "exhaust_gate_budget", False):
            kwargs["gate_fix_limit"] = 0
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
        def publish_authorization():
            return authorization.publish(self.project, self.contract, "api", result["attribution_path"],
                                         result["attribution_sha256"], attribution=attribution)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = [future.result() for future in (pool.submit(publish_authorization),
                                                            pool.submit(publish_authorization))]
        self.assertEqual(first, second)
        granted = first
        self.assertEqual("authorized", granted["status"])
        self.assertEqual({"a": ["a.txt"]}, granted["record"]["write_scopes"])
        self.assertEqual(["a", "b"], granted["record"]["execution_order"])
        self.assertEqual("author-a", granted["record"]["starting_slices"]["a"]["author_agent_id"])
        self.assertEqual(granted, authorization.publish(self.project, self.contract, "api", result["attribution_path"],
                                                         result["attribution_sha256"], attribution=attribution))
        source = self.repo / "a.txt"
        original = source.read_text()
        source.write_text("subsequent scoped edit\n")
        self.assertEqual(record, proof.verify(self.contract, "api", result["attribution_path"],
                                              result["attribution_sha256"], attribution=attribution))
        self.assertEqual(granted["record"], authorization.verify_historical(self.contract, "api", granted["path"],
                                                                            granted["sha256"], attribution=attribution))
        with self.assertRaises(ValueError):
            authorization.publish(self.project, self.contract, "api", result["attribution_path"],
                                  result["attribution_sha256"], attribution=attribution)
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
        def reserve_attempt():
            return reservation.reserve(self.project, self.contract, "api", result["attribution_path"],
                                       result["attribution_sha256"], attribution=attribution)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = [future.result() for future in (pool.submit(reserve_attempt), pool.submit(reserve_attempt))]
        self.assertEqual(first, second)
        self.assertEqual("reserved", first["status"])
        state = json.loads(Path(first["state_path"]).read_text())
        self.assertEqual(1, state["gate_fix_count"])
        self.assertEqual(1, workflow.validate_history(self.contract, "api")["gate_fix_budget"]["current_used_attempts"])
        self.assertEqual(first, reserve_attempt())
        pending = reservation.pending(self.contract, "api", attribution=attribution)
        self.assertEqual(first["state_path"], pending["path"])
        self.assertEqual(granted["record"], pending["authorization"])
        self.assertEqual(pending, reservation.verify_historical(self.contract, "api", pending["path"],
                                                                pending["sha256"], attribution=attribution))
        prepared = checkpoint.publish(self.contract, "api", "a", attribution=attribution)
        self.assertEqual("repair", prepared["record"]["mode"])
        self.assertEqual("author-a", prepared["record"]["author_agent_id"])
        self.assertEqual(prepared, checkpoint.publish(self.contract, "api", "a", attribution=attribution))
        self.assertEqual(prepared["record"], checkpoint.verify_current(self.contract, "api", "a", prepared["path"],
                                                                       prepared["sha256"], attribution=attribution))
        identifier = "auto-slice-failed-check-" + prepared["sha256"]
        task = dispatch.task_for(self.contract, value, "api", "a", identifier, prepared["path"], prepared["sha256"],
                                 granted["record"], workflow=workflow)
        original_author = workflow.history(self.run / "api/slices/a")[0][2]
        original_task = json.loads(Path(original_author["implementation_task_path"]).read_text())
        self.assertEqual(original_task["baseline_dir"], task["baseline_dir"])
        self.assertEqual(original_task["touched"], task["touched"])
        self.assertEqual(["a.txt"], task["write_scope"])
        altered = {**granted["record"], "write_scopes": {"a": ["b.txt"]}}
        with self.assertRaises(ValueError):
            dispatch.task_for(self.contract, value, "api", "a", identifier, prepared["path"], prepared["sha256"],
                              altered, workflow=workflow)
        prompt = dispatch.bound_prompt(value, "api", "a", self.run / "tasks" / (identifier + ".json"),
                                       prepared["path"], prepared["sha256"], prepared["record"], granted["record"],
                                       record, workflow=workflow)
        self.assertIn('"write_scope": ["a.txt"]', prompt)
        self.assertIn('"author_agent_id": "author-a"', prompt)
        self.assertIn('"failed_phase": "' + failed["phase_id"] + '"', prompt)
        with self.assertRaises(ValueError):
            dispatch.bound_prompt(value, "api", "a", self.run / "tasks" / (identifier + ".json"),
                                  prepared["path"], prepared["sha256"], prepared["record"], altered, record,
                                  workflow=workflow)
        with self.assertRaises(ValueError):
            checkpoint.publish(self.contract, "api", "b", attribution=attribution)
        self.assertFalse((Path(prepared["path"]).parent / "b-source.json").exists())
        source.write_text("subsequent scoped edit\n")
        self.assertEqual(prepared["record"], checkpoint.verify_historical(self.contract, "api", "a", prepared["path"],
                                                                          prepared["sha256"], workflow=workflow))
        with self.assertRaises(ValueError):
            checkpoint.verify_current(self.contract, "api", "a", prepared["path"], prepared["sha256"],
                                      attribution=attribution)
        source.write_text(original)
        captured = Path(prepared["record"]["start_manifest"])
        captured_original = captured.read_bytes()
        captured.write_text("{}")
        with self.assertRaises(ValueError):
            checkpoint.verify_historical(self.contract, "api", "a", prepared["path"], prepared["sha256"], workflow=workflow)
        captured.write_bytes(captured_original)
        rows = workflow.history(self.run / "api")
        inherited = (*rows[-1][:1], Path(first["state_path"] + ".later"), dict(rows[-1][2]))
        with patch.object(attribution.workflow, "history", return_value=rows + [inherited]), \
             patch.object(attribution.workflow, "validate_history"), \
             patch.object(authorization, "verify_historical", return_value=granted["record"]), \
             patch.object(reservation, "load", return_value=authorization):
            self.assertEqual(first["state_path"], reservation.pending(self.contract, "api", attribution=attribution)["path"])
        terminal = (rows[-1][0] + 1, Path(first["state_path"] + ".terminal"), {"status": "blocked"})
        with patch.object(attribution.workflow, "history", return_value=rows + [terminal]):
            self.assertIsNone(reservation.pending(self.contract, "api", attribution=attribution))
        resumed = (terminal[0] + 1, Path(first["state_path"] + ".resumed"), {"status": "reviewed"})
        with patch.object(attribution.workflow, "history", return_value=rows + [terminal, resumed]), \
             patch.object(attribution.workflow, "validate_history"), \
             patch.object(authorization, "verify_historical", return_value=granted["record"]), \
             patch.object(reservation, "load", return_value=authorization):
            self.assertEqual(first["state_path"], reservation.pending(self.contract, "api", attribution=attribution)["path"])
        blocked = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable),
                                 datetime.now(timezone.utc) + timedelta(seconds=90))
        self.assertEqual("blocked", blocked["status"], blocked)
        self.assertEqual("slice-check-repair", blocked["stage"])
        self.assertEqual(first["state_path"], blocked["reservation_path"])
        state_path = Path(first["state_path"])
        original_state = state_path.read_bytes()
        state["gate_fix_count"] = 0
        state_path.write_text(json.dumps(state))
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        state_path.write_bytes(original_state)
        evidence = json.loads(Path(failed["evidence_paths"]["gate.tests"]).read_text())
        execution = json.loads(Path(evidence["execution_record"]).read_text())
        log = Path(execution["log"])
        log.write_text(log.read_text() + "changed")
        with self.assertRaises(ValueError):
            proof.verify(self.contract, "api", result["attribution_path"], result["attribution_sha256"], attribution=attribution)
        with self.assertRaises(ValueError):
            authorization.verify_historical(self.contract, "api", granted["path"], granted["sha256"], attribution=attribution)
        with self.assertRaises(ValueError):
            self.run_attribution("gates")

    def test_independent_pre_review_attribution_binds_failure_and_original_writer(self):
        self.fail_early = True
        self.exhaust_gate_budget = True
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
        before = workflow.history(self.run / "api")
        with self.assertRaisesRegex(ValueError, "Gate-fix budget exhausted"):
            reservation.reserve(self.project, self.contract, "api", result["attribution_path"],
                                result["attribution_sha256"], attribution=attribution)
        self.assertEqual(before, workflow.history(self.run / "api"))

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
