"""Reproduce the missing autonomous recovery after a sliced plan assessment."""

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from test_autonomous_slice_implementation import (
    AutomaticTwoSliceTests, auto, author_script, combined_host_script, slice_accept, slice_checks, slice_review, workflow,
)


class SlicedPlanGapReproduction(AutomaticTwoSliceTests):
    def test_sliced_plan_gap_currently_stops_after_checker(self):
        self.prepare_run(check_code="print('slice check passed')", gate_code="print('gate passed')", checker=True,
                         complete_inventory=True, full_repair_policy=True,
                         expanded_slice_scope=getattr(self, "unregistered_work", False))
        host = combined_host_script()
        start = host.index('if prompt.startswith("Bound assessment inputs"):')
        end = host.index('item=bound["slice_id"]', start)
        host = host[:start] + '''if prompt.startswith("Bound assessment inputs"):
 answer=json.dumps({"assessment":{"requirements_match":True,"criteria":[{"criterion_id":"fix.ac-1",
  "implementation":"partial","verification":"unverified","reason":"part a remains incomplete",
  "evidence_paths":[]}]},"static_evidence":[]})
 for e in [{"type":"thread.started","thread_id":"checker-repo"},{"type":"item.completed","item":{"type":"agent_message","text":answer}},{"type":"turn.completed","usage":{}}]: print(json.dumps(e))
 sys.exit(0)
''' + host[end:]
        self.executable.write_text(host)
        path = Path(__file__).resolve().parents[2] / "lib/autonomous_schedule.py"
        spec = importlib.util.spec_from_file_location("ship_test_sliced_plan_gap_scheduler", path)
        schedule = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(schedule)
        selection, _, _, _, _, gate = schedule.slice_components()
        components = (selection, auto, slice_checks, slice_review, slice_accept, gate)
        args = (self.project, self.contract, "codex", str(self.executable))
        deadline = time.monotonic() + 1200
        original_load = schedule.load
        def loaded(name):
            if name == "autonomous_slice_plan_gap":
                return SimpleNamespace(advance=lambda project, contract, repo, host, executable:
                    schedule.assessment.advance(project, contract, repo, host, executable, verify_models=False))
            return original_load(name)
        with patch.object(schedule, "slice_components", return_value=components), \
                patch.object(schedule, "load", side_effect=loaded), \
                patch.object(auto.implementation.review, "ensure_models"), \
                patch.object(slice_review.repository_review, "ensure_models"), \
                patch.object(schedule.review, "ensure_models"), \
                patch.object(schedule.assessment.review, "ensure_models"):
            result = schedule.step(*args)
            while result["status"] not in {"completed", "blocked"} and time.monotonic() < deadline:
                time.sleep(.1)
                result = schedule.step(*args)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual(["fix.ac-1"], result["criterion_ids"])
        self.assertEqual("gates-passed", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertTrue(Path(result["assessment_path"]).is_file())
        routing_path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_routing.py"
        routing_spec = importlib.util.spec_from_file_location("ship_test_sliced_plan_gap_route", routing_path)
        routing = importlib.util.module_from_spec(routing_spec)
        routing_spec.loader.exec_module(routing)
        observation = routing.inspect(self.contract, "api", result["assessment_path"], workflow=workflow)
        self.assertEqual("ready", observation["status"], observation)
        self.assertEqual(["a", "b"], observation["execution_order"])
        self.assertEqual({"a", "b"}, set(observation["accepted_slices"]))
        published = routing.publish(self.contract, "api", result["assessment_path"], workflow=workflow,
                                    journal=schedule.journal)
        self.assertEqual("ready", published["status"], published)
        self.assertEqual(observation, published["record"])
        replay = routing.publish(self.contract, "api", result["assessment_path"], workflow=workflow,
                                 journal=schedule.journal)
        self.assertEqual(published, replay)
        historic = routing.verify_historical(self.contract, "api", published["path"], published["sha256"], workflow=workflow)
        self.assertEqual(observation, historic)
        saved = Path(published["path"]).read_bytes()
        Path(published["path"]).write_bytes(saved + b" ")
        with self.assertRaises(ValueError):
            routing.verify_historical(self.contract, "api", published["path"], published["sha256"], workflow=workflow)
        Path(published["path"]).write_bytes(saved)
        auth_path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_authorization.py"
        auth_spec = importlib.util.spec_from_file_location("ship_test_sliced_plan_gap_authorization", auth_path)
        authorization = importlib.util.module_from_spec(auth_spec)
        auth_spec.loader.exec_module(authorization)
        granted = authorization.publish(self.contract, "api", result["assessment_path"], workflow=workflow,
                                         journal=schedule.journal)
        self.assertEqual("ready", granted["status"], granted)
        self.assertEqual(["a", "b"], granted["record"]["execution_order"])
        self.assertEqual(granted["record"], authorization.verify_historical(
            self.contract, "api", granted["path"], granted["sha256"], workflow=workflow))
        reserve_path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_reservation.py"
        reserve_spec = importlib.util.spec_from_file_location("ship_test_sliced_plan_gap_reservation", reserve_path)
        reservation = importlib.util.module_from_spec(reserve_spec)
        reserve_spec.loader.exec_module(reservation)
        reserved = reservation.reserve(self.contract, "api", result["assessment_path"], workflow=workflow,
                                       journal=schedule.journal)
        self.assertEqual("reserved", reserved["status"], reserved)
        self.assertEqual(reserved, reservation.reserve(self.contract, "api", result["assessment_path"],
                                                        workflow=workflow, journal=schedule.journal))
        budget = workflow.review_budget_status(self.contract, "api")
        self.assertEqual(1, budget["reserved_passes"])
        self.assertEqual(reserved["path"], budget["reserved_slice_plan_gap_path"])
        value = workflow.contract(self.contract)
        self.assertTrue(workflow.pending_slice_reservation_marker(self.contract, value, "api",
                                                                  workflow.history(self.run / "api")))
        path = Path(reserved["path"])
        saved = path.read_bytes()
        import json
        forged = json.loads(saved)
        forged["remaining_before"] += 1
        path.write_text(json.dumps(forged))
        with self.assertRaises(ValueError):
            workflow.review_budget_status(self.contract, "api")
        path.write_bytes(saved)
        checkpoint_path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_checkpoint.py"
        checkpoint_spec = importlib.util.spec_from_file_location("ship_test_sliced_plan_gap_checkpoint", checkpoint_path)
        checkpoint = importlib.util.module_from_spec(checkpoint_spec)
        checkpoint_spec.loader.exec_module(checkpoint)
        source = workflow.history(self.run / "api")[-1][2]["source_manifest"]
        target = checkpoint.derive(self.contract, "api", granted["path"], granted["sha256"], "a", source,
                                   workflow=workflow)
        self.assertEqual("repair", target["mode"])
        self.assertEqual("author-a", target["author_agent_id"])
        self.assertEqual(reserved["sha256"], target["reservation_sha256"])
        published_checkpoint = checkpoint.publish(self.contract, "api", "a", workflow=workflow, journal=schedule.journal)
        self.assertEqual("ready", published_checkpoint["status"])
        self.assertEqual("author-a", published_checkpoint["record"]["author_agent_id"])
        self.assertEqual(published_checkpoint, checkpoint.publish(self.contract, "api", "a", workflow=workflow,
                                                                   journal=schedule.journal))
        self.assertEqual(published_checkpoint["record"], checkpoint.verify_current(
            self.contract, "api", "a", published_checkpoint["path"], published_checkpoint["sha256"], workflow=workflow))
        content = (self.repo / "a.txt").read_bytes()
        (self.repo / "a.txt").write_bytes(b"outside edit\n")
        with self.assertRaises(ValueError):
            checkpoint.verify_current(self.contract, "api", "a", published_checkpoint["path"],
                                      published_checkpoint["sha256"], workflow=workflow)
        (self.repo / "a.txt").write_bytes(content)
        phase_path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_phase.py"
        phase_spec = importlib.util.spec_from_file_location("ship_test_sliced_plan_gap_phase", phase_path)
        phase = importlib.util.module_from_spec(phase_spec)
        phase_spec.loader.exec_module(phase)
        from datetime import datetime, timezone
        accepted = workflow.guarded_load(published_checkpoint["record"]["previous_state_path"], value)
        boundary = {"repo": "api", "slice_id": "a", "integration_checkpoint_path": published_checkpoint["path"],
                    "phase_id": "auto-slice-plan-gap-" + published_checkpoint["sha256"],
                    "integration_checkpoint_sha256": published_checkpoint["sha256"], "event": "phase-start",
                    "phase": "review-fix", "action": "integration-fix", "agent_id": "author-a",
                    "previous_state_path": published_checkpoint["record"]["previous_state_path"],
                    "previous_state_sha256": published_checkpoint["record"]["previous_state_sha256"],
                    "round": accepted["latest_review_round"], "at": datetime.now(timezone.utc).isoformat()}
        self.assertEqual("author-a", phase.validate_start(self.contract, boundary, workflow=workflow)["author_agent_id"])
        dispatch_path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_dispatch.py"
        dispatch_spec = importlib.util.spec_from_file_location("ship_test_sliced_plan_gap_dispatch", dispatch_path)
        dispatch = importlib.util.module_from_spec(dispatch_spec)
        dispatch_spec.loader.exec_module(dispatch)
        phase_id = "auto-slice-plan-gap-" + published_checkpoint["sha256"]
        task = dispatch.task_for(self.contract, value, "api", "a", phase_id, published_checkpoint["path"],
                                 published_checkpoint["sha256"], granted["record"], workflow=workflow)
        initial = workflow.history(self.run / "api/slices/a")[0][2]
        original_task = workflow.guarded_load(initial["implementation_task_path"], value)
        self.assertEqual(original_task["baseline_dir"], task["baseline_dir"])
        self.assertEqual(original_task["touched"], task["touched"])
        task_path = self.run / "tasks" / (phase_id + ".json")
        command = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_artifacts.py", "init-task",
                   "--contract", self.contract, "--repo", "api", "--touched", task["touched"],
                   "--baseline", task["baseline_dir"], "--evidence-dir", task["evidence_dir"], "--out", str(task_path),
                   "--slice", "a", "--schedule", self.schedule, "--slice-phase-id", phase_id,
                   "--source-scope", task["source_scope"], "--integration-checkpoint", published_checkpoint["path"]]
        initialized = subprocess.run(command, cwd=self.project, capture_output=True, text=True, timeout=120)
        self.assertEqual(0, initialized.returncode, initialized.stderr)
        self.assertEqual(task, json.loads(task_path.read_text()))
        prompt = dispatch.bound_prompt(value, "api", "a", self.run / "tasks" / (phase_id + ".json"),
            published_checkpoint["path"], published_checkpoint["sha256"], published_checkpoint["record"],
            granted["record"], workflow.guarded_load(result["assessment_path"], value), workflow=workflow)
        self.assertIn("part a", prompt)
        self.assertIn("part a remains incomplete", prompt)
        source = workflow.manifest(value, "api", published_checkpoint["record"]["start_manifest"])
        scope_path = Path(task["source_scope"])
        scope_path.parent.mkdir(parents=True, exist_ok=True)
        scope_path.write_text(json.dumps(sorted(source["files"])))
        code = author_script()
        self.assertIn('write_text("a1\\n")', code)
        code = code.replace('write_text("a1\\n")', 'write_text("a2\\n")')
        if getattr(self, "unregistered_work", False):
            self.assertIn('call("scope-check")\n', code)
            if self.unregistered_work == "completed":
                code = code.replace('call("scope-check")\n',
                    '(pathlib.Path(task["repo_path"])/"a-new.txt").write_text("new work\\n")\n', 1)
            else:
                code = code.replace('prompt=sys.stdin.read()\n',
                    'prompt=sys.stdin.read()\nprint(json.dumps({"type":"thread.started","thread_id":"author-a"}),flush=True)\n', 1)
                code = code.replace('call("scope-check")\n',
                    '(pathlib.Path(task["repo_path"])/"a-new.txt").write_text("new work\\n")\ncall("scope-check")\n', 1)
        self.executable.write_text(code)
        phase_fields = {"slice_id": "a", "action": "integration-fix", "agent_id": "author-a",
                        "round": accepted["latest_review_round"], "previous_state_path": target["previous_state_path"],
                        "previous_state_sha256": target["previous_state_sha256"],
                        "integration_checkpoint_path": published_checkpoint["path"],
                        "integration_checkpoint_sha256": published_checkpoint["sha256"]}
        actor = auto.phase.start(self.project, self.contract, phase_id, "review-fix", "api", "codex", str(self.executable),
                                 prompt, session_id="author-a", phase_fields=phase_fields)
        self.assertTrue(actor.get("worker_pid"), actor)
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            observed = auto.phase.agent_operation.inspect(self.run / "operations", phase_id)
            if observed["status"] not in {"running", "uncertain", "absent"}:
                break
            time.sleep(.1)
        journal_path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_journal.py"
        journal_spec = importlib.util.spec_from_file_location("ship_test_sliced_plan_gap_journal", journal_path)
        journal_proof = importlib.util.module_from_spec(journal_spec)
        journal_spec.loader.exec_module(journal_proof)
        journal_snapshot = journal_proof.snapshot(self.contract, value, "api", "a", phase_id, task_path, workflow=workflow)
        self.assertIn("a.txt", journal_snapshot["prepared"])
        self.assertEqual(journal_snapshot, journal_proof.verify(self.contract, value, "api", "a", phase_id, task_path,
                                                               journal_snapshot, workflow=workflow))
        evidence_path = Path(next(iter(journal_snapshot["prepared"]["a.txt"]["artifact_hashes"])))
        evidence_bytes = evidence_path.read_bytes()
        evidence_path.write_bytes(evidence_bytes + b" ")
        with self.assertRaises(ValueError):
            journal_proof.verify(self.contract, value, "api", "a", phase_id, task_path, journal_snapshot, workflow=workflow)
        evidence_path.write_bytes(evidence_bytes)
        if getattr(self, "unregistered_work", False):
            if self.unregistered_work == "completed":
                self.assertEqual("result", observed["status"], observed)
            else:
                self.assertIn(observed["status"], {"process-failed", "incomplete-result"}, observed)
            command = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_artifacts.py",
                       "--task", str(task_path), "scope-check", "--reconcile"]
            reconciled = subprocess.run(command, cwd=self.project, capture_output=True, text=True, timeout=120)
            self.assertEqual(0, reconciled.returncode, reconciled.stderr)
            report = json.loads(reconciled.stdout)
            self.assertEqual(["a-new.txt"], report["unowned_paths"])
            self.assertEqual("new work\n", (self.repo / "a-new.txt").read_text())
            reconciliation_path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_reconciliation.py"
            reconciliation_spec = importlib.util.spec_from_file_location("ship_test_sliced_plan_gap_reconciliation", reconciliation_path)
            verifier = importlib.util.module_from_spec(reconciliation_spec)
            reconciliation_spec.loader.exec_module(verifier)
            checked = verifier.verify_report(self.contract, value, "api", "a", phase_id, report, workflow=workflow)
            self.assertEqual(["a-new.txt"], checked["paths"])
            recorded = verifier.publish_report(self.contract, "api", "a", phase_id, report,
                                               workflow=workflow, journal=schedule.journal)
            self.assertEqual(["a-new.txt"], recorded["record"]["paths"])
            retry_path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_retry.py"
            retry_spec = importlib.util.spec_from_file_location("ship_test_sliced_plan_gap_retry", retry_path)
            retry = importlib.util.module_from_spec(retry_spec)
            retry_spec.loader.exec_module(retry)
            category = retry.failure_category(observed, self.run / "operations", phase_id,
                {"path": recorded["path"], "sha256": recorded["sha256"]}, task["evidence_dir"])
            self.assertEqual("scope-reconciliation" if self.unregistered_work == "completed" else "technical", category)
            partial = verifier.publish_partial(self.contract, "api", "a", phase_id,
                {"path": recorded["path"], "sha256": recorded["sha256"]}, workflow=workflow, journal=schedule.journal)
            ended = auto.phase.finish(self.project, self.contract, phase_id,
                                      status="blocked" if self.unregistered_work == "completed" else "failed",
                                      checkpoint_path=partial["path"])
            self.assertEqual("recorded", ended["status"], ended)
            replayed = retry.validate_chain(self.contract, value, "api", "a", Path(published_checkpoint["path"]),
                published_checkpoint["sha256"], published_checkpoint["record"], 1, datetime.now(timezone.utc).isoformat(),
                workflow=workflow)
            self.assertEqual(["a-new.txt"], replayed["reconciled"])
            self.assertEqual(1, replayed["scope_used"] if self.unregistered_work == "completed" else replayed["technical_used"])
            verified_retry = checkpoint.verify_retry(self.contract, "api", "a", published_checkpoint["path"],
                published_checkpoint["sha256"], 1, datetime.now(timezone.utc).isoformat(), workflow=workflow)
            self.assertEqual(["a-new.txt"], verified_retry["chain"]["reconciled"])
            pending_file = self.repo / "a-new.txt"
            preserved = pending_file.read_bytes()
            pending_file.write_text("intervening user edit\n")
            with self.assertRaises(ValueError):
                checkpoint.verify_retry(self.contract, "api", "a", published_checkpoint["path"],
                    published_checkpoint["sha256"], 1, datetime.now(timezone.utc).isoformat(), workflow=workflow)
            pending_file.write_bytes(preserved)
            forged = {**report, "unowned_paths": ["outside.txt"]}
            with self.assertRaises(ValueError):
                verifier.verify_report(self.contract, value, "api", "a", phase_id, forged, workflow=workflow)
            return
        self.assertEqual("result", observed["status"], observed)
        self.assertEqual("a2\n", (self.repo / "a.txt").read_text())
        result_module = auto.load("agent_slice_gate_result")
        handoff = result_module.decode(observed["agent"]["result"])
        draft, matrix = result_module.handoff_paths(handoff, task["evidence_dir"])
        handoff_path = scope_path.parent / "checkpoint.json"
        auto.implementation.publish_once(Path(self.contract), handoff_path, result_module.checkpoint(
            phase_id, "author-a", draft, task_path, matrix, hash_file=auto.journal.file_sha256))
        ended = auto.phase.finish(self.project, self.contract, phase_id, status="passed", checkpoint_path=str(handoff_path))
        self.assertEqual("recorded", ended["status"], ended)
        historic = checkpoint.verify_historical(self.contract, "api", "a", published_checkpoint["path"],
                                                 published_checkpoint["sha256"], workflow=workflow)
        self.assertEqual(published_checkpoint["record"], historic)
        current_bytes = (self.repo / "a.txt").read_bytes()
        (self.repo / "a.txt").write_text("later work\n")
        self.assertEqual(historic, checkpoint.verify_historical(self.contract, "api", "a", published_checkpoint["path"],
                                                                 published_checkpoint["sha256"], workflow=workflow))
        (self.repo / "a.txt").write_bytes(current_bytes)
        proof_path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_operation.py"
        proof_spec = importlib.util.spec_from_file_location("ship_test_sliced_plan_gap_operation", proof_path)
        proof = importlib.util.module_from_spec(proof_spec)
        proof_spec.loader.exec_module(proof)
        start = workflow.guarded_load(self.run / "telemetry" / (phase_id + "-start.json"), value)
        touched = ended["phase"]["slice_plan_gap_journal"]["touched"]
        scope = sorted(set(source["files"]) | set(touched))
        final = workflow.state.capture(self.repo, scope, (), workflow.repo_read_excludes(value, "api"),
                                       policies=workflow.read_policy(value))
        checked = proof.verify_full_sources(self.contract, value, "api", "a", phase_id, published_checkpoint["sha256"],
            start, ended["phase"], final, touched, task["write_scope"], workflow=workflow)
        self.assertEqual(["a.txt"], checked["changed"])
        capsule = Path(task["evidence_dir"]) / "capsules" / (phase_id + ".json")
        auto.implementation.artifact_helper(self.project, "--task", task_path, "capsule", draft,
                                             "--agent-id", "author-a", "--out", capsule)
        final_path, request_path = scope_path.parent / "source.json", scope_path.parent / "transition-request.json"
        auto.implementation.publish_once(Path(self.contract), final_path, final)
        request = {"status": "edited-unverified", "action": "integration-fix", "source_manifest": str(final_path),
                   "base_manifest": accepted["base_manifest"], "touched": touched, "repair_phase_id": phase_id,
                   "integration_path": published_checkpoint["path"], "slice_plan_gap_task_path": str(task_path),
                   "slice_plan_gap_capsule_path": str(capsule)}
        if matrix is not None:
            request["matrix_path"] = str(matrix)
        auto.implementation.publish_once(Path(self.contract), request_path, request)
        rows = workflow.history(self.run / "api/slices/a")
        out = self.run / "api/slices/a" / ("state-" + str(len(rows) + 1) + ".json")
        auto.implementation.review.helper(self.project, "slice-transition", "--contract", self.contract, "--repo", "api",
                                          "--slice", "a", "--schedule", self.schedule, "--file", request_path, "--out", out)
        self.assertEqual("edited-unverified", workflow.history(self.run / "api/slices/a")[-1][2]["status"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SlicedPlanGapReproduction("test_sliced_plan_gap_currently_stops_after_checker")])
