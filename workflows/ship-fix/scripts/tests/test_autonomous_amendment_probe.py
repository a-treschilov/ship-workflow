"""Exercise source-bound selection of empirical amendment checks."""

import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from test_agent_assessment import AgentAssessmentTests, auto, workflow
from lifecycle_fixtures import LifecycleFixture

probe = auto.load("autonomous_amendment_probe")
execution = auto.load("autonomous_amendment_execution")




class ProbeRealTests(AgentAssessmentTests):
    def test_explicit_proposal_blocker_is_not_retried(self):
        audit = workflow.validate_history(self.contract, "api")
        criterion = copy.deepcopy(self.c["criteria"][0])
        criterion.update(id="fix.extra-runtime", requirement="Keep runtime behavior", verification="Exercise behavior")
        approval = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
                    "contract_sha256": workflow.sha(self.contract), "previous_amendment_sha256": None,
                    "previous_states": {"api": {"path": audit["state_path"], "sha256": audit["state_sha256"],
                                                 "history_sha256": audit["history_sha256"]}},
                    "approved_by": "user", "decision": "approve", "user_question": "Add requirement?",
                    "user_answer": "Yes", "reason": "Approved addition",
                    "approved_at": datetime.now(timezone.utc).isoformat(), "criteria": [criterion]}
        workflow.register_fix_amendment(self.contract, approval)
        self.set_response({"status": "blocked", "reason": "External system is unavailable"})
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        with patch.object(probe.phase, "start", side_effect=AssertionError("Unexpected nested dispatch")):
            absent = probe.advance(*args, verify_models=False, observe_only=True)
        self.assertEqual("uncertain", absent["status"])
        self.assertFalse(any(self.run.glob("operations/*-task.json")))
        deadline, result = time.monotonic() + 180, {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = probe.advance(*args, verify_models=False)
            time.sleep(.02)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("External system is unavailable", result["reason"])
        self.assertEqual(0, result["technical_retries_used"])
        self.assertEqual(result, probe.advance(*args, verify_models=False))
        self.assertFalse(any(self.run.glob("operations/*-retry-*-task.json")))

    def test_check_protection_preserves_preexisting_unscoped_work(self):
        protection = auto.load("autonomous_check_protection")
        notes = self.repo / "user-notes.txt"
        notes.write_text("user work\n")
        (self.run / "operations").mkdir(exist_ok=True)
        value = workflow.contract(self.contract)
        previous = workflow.history(self.run / "api", value)[-1][2]
        checkpoint = protection.prepare(self.contract, value, "api", "check-protection-test", previous,
                                        workflow=workflow, journal=execution.journal)
        self.assertEqual([], protection.verify(self.contract, value, "api", "check-protection-test", checkpoint,
                                                workflow=workflow, journal=execution.journal))
        new_file = self.repo / "new-user-work.txt"
        new_file.write_text("arrived after capture\n")
        with self.assertRaises(ValueError):
            protection.verify(self.contract, value, "api", "check-protection-test", checkpoint,
                              workflow=workflow, journal=execution.journal, require_complete=True)
        new_file.unlink()
        notes.write_text("changed by command\n")
        with self.assertRaises(ValueError):
            protection.verify(self.contract, value, "api", "check-protection-test", checkpoint,
                              workflow=workflow, journal=execution.journal)
        record = json.loads(Path(checkpoint["baselines"]["path"]).read_text())
        self.assertEqual("user work\n", (Path(record["baseline_dir"]) / "user-notes.txt").read_text())



    def exercise_command(self, fails, invalid_first=False, technical_first=False, corrupt_user=False, bound=False,
                         retired_first=False, assess=False, predispatch_first=False):
        audit = workflow.validate_history(self.contract, "api")
        criterion = copy.deepcopy(self.c["criteria"][0])
        criterion.update(id="fix.extra-runtime", requirement="Keep runtime behavior", verification="Exercise behavior")
        approval = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
                    "contract_sha256": workflow.sha(self.contract), "previous_amendment_sha256": None,
                    "previous_states": {"api": {"path": audit["state_path"], "sha256": audit["state_sha256"],
                                                 "history_sha256": audit["history_sha256"]}},
                    "approved_by": "user", "decision": "approve", "user_question": "Add requirement?",
                    "user_answer": "Yes", "reason": "Approved addition",
                    "approved_at": datetime.now(timezone.utc).isoformat(), "criteria": [criterion]}
        workflow.register_fix_amendment(self.contract, approval)
        assertion = "before\n" if fails else "after\n"
        if corrupt_user:
            (self.repo / "user-notes.txt").write_text("user work\n")
        command = "from pathlib import Path; assert Path('source.txt').read_text() == " + repr(assertion)
        if corrupt_user:
            command += "; Path('user-notes.txt').write_text('overwritten')"
        entry = {"criterion_id": "fix.extra-runtime", "argv": [sys.executable, "-c",
                 command],
                 "reason": "Exercise the added behavior"}
        if invalid_first:
            answer = json.dumps({"checks": [entry]})
            script = ('#!' + sys.executable + '\nimport json,sys\nprompt=sys.stdin.read()\n'
                      'answer=' + repr(answer) + ' if "-retry-1" in prompt else "invalid response"\n'
                      'for item in [{"type":"thread.started","thread_id":"checker-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(item))\n')
            self.executable.write_text(script)
            self.executable.chmod(0o755)
        else:
            self.set_response({"checks": [entry]})
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        selected = workflow.sha(self.contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        def advance_execution():
            if not bound:
                return execution.advance(*args, verify_models=False)
            with execution.runtime.state.controller_binding.scope(self.contract, policy, selected):
                return execution.advance(*args, verify_models=False)
        def advance_probe():
            if not bound:
                return probe.advance(*args, verify_models=False)
            with execution.runtime.state.controller_binding.scope(self.contract, policy, selected):
                return probe.advance(*args, verify_models=False)
        deadline, result = time.monotonic() + 180, {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = advance_probe()
            time.sleep(.02)
        self.assertEqual("ready", result["status"], result)
        self.assertEqual([entry], result["checks"])
        self.assertEqual(1 if invalid_first else 0, result["technical_retries_used"])
        self.assertEqual(result, advance_probe())
        if retired_first or predispatch_first:
            def fail_before_intent(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
                current = execution.runtime.state.controller_binding.current()
                marker = directory / (identifier + "-worker-binding.json")
                execution.journal.publish(marker, execution.journal.worker_binding_record(identifier, current),
                                          policy_contract=policy_contract)
                launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
                          "stdin_sha256": None, "locks": locks, "policy_contract": policy_contract,
                          "worker_binding_sha256": workflow.sha(marker)}
                execution.journal.publish(directory / (identifier + "-worker-request.json"), launch,
                                          policy_contract=policy_contract)
                if predispatch_first:
                    intent = {**launch, "binding_handoff_required": True, "started_at": execution.journal.now()}
                    intent_path = directory / (identifier + "-intent.json")
                    execution.journal.publish(intent_path, intent, policy_contract=policy_contract)
                    stdout, stderr = [directory / (identifier + suffix) for suffix in ("-stdout", "-stderr")]
                    stdout.write_bytes(b"")
                    stderr.write_bytes(b"")
                    execution.journal.publish(directory / (identifier + "-result.json"), {
                        "schema_version": 1, "id": identifier, "intent_sha256": workflow.sha(intent_path),
                        "exit_code": None, "error": "Agent preflight failed: fixture",
                        "stdout_sha256": workflow.sha(stdout), "stderr_sha256": workflow.sha(stderr),
                        "finished_at": execution.journal.now()}, policy_contract=policy_contract)
                else:
                    (directory / (identifier + "-worker-stderr")).write_text("failed before intent")
                return None
            with patch.object(execution.journal, "start_worker", side_effect=fail_before_intent):
                first = advance_execution()
            self.assertEqual("running", first["status"], first)
        if technical_first:
            installed = self.project / ".agents/workflows/ship-fix"
            saved = installed.with_name("ship-fix-saved")
            installed.rename(saved)
            try:
                (installed / "scripts").mkdir(parents=True)
                (installed / "scripts/ship_state.py").symlink_to(saved.resolve() / "scripts/ship_state.py")
                first = advance_execution()
                self.assertEqual("running", first["status"], first)
                operations = self.run / "operations"
                observation = {"status": "running"}
                while observation["status"] in {"absent", "running", "uncertain"} and time.monotonic() < deadline:
                    observation = execution.journal.inspect(operations, first["phase_id"])
                    time.sleep(.02)
                self.assertEqual("finished", observation["status"], observation)
                self.assertNotEqual(0, observation["result"]["exit_code"])
            finally:
                shutil.rmtree(installed)
                saved.rename(installed)
        check = {"status": "running"}
        while check["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            check = advance_execution()
            time.sleep(.02)
        if corrupt_user:
            self.assertEqual("blocked", check["status"], check)
            self.assertIn("source protection failed", check["reason"])
            record = json.loads(Path(check["protection"]["path"]).read_text())
            self.assertEqual("user work\n", (Path(record["baseline_dir"]) / "user-notes.txt").read_text())
            return
        self.assertEqual("ready", check["status"], check)
        if technical_first or retired_first or predispatch_first:
            self.assertIn("-retry-1/", check["evidence"]["fix.extra-runtime"])
        evidence = json.loads(Path(check["evidence"]["fix.extra-runtime"]).read_text())
        self.assertEqual("failed" if fails else "passed", evidence["status"])
        self.assertEqual(check, advance_execution())
        if bound:
            selection = json.loads(Path(check["selection_path"]).read_text())
            operation = selection["evidence"][0]["operation"]
            marker = self.run / "operations" / (operation["id"] + "-handoff-complete.json")
            self.assertEqual(workflow.sha(marker), operation["artifact_hashes"][str(marker)])
            conflicting_retirement = self.run / "operations" / (operation["id"] + "-amendment-retry.json")
            conflicting_retirement.write_text("{}")
            try:
                with self.assertRaisesRegex(ValueError, "retired before intent"):
                    execution.load("autonomous_amendment_evidence").validate(
                        self.contract, workflow.contract(self.contract, inherited_policy=policy, expected_sha256=selected),
                        "api", selection["state_path"], selection, workflow=workflow)
            finally:
                conflicting_retirement.unlink()
            result_path = self.run / "operations" / (operation["id"] + "-result.json")
            saved_result = result_path.read_bytes()
            invalid_result = json.loads(saved_result)
            invalid_result["schema_version"] = 999
            result_path.write_text(json.dumps(invalid_result))
            forged_result = copy.deepcopy(selection)
            forged_result["evidence"][0]["operation"]["artifact_hashes"][str(result_path)] = workflow.sha(result_path)
            try:
                with self.assertRaisesRegex(ValueError, "operation differs"):
                    execution.load("autonomous_amendment_evidence").validate(
                        self.contract, workflow.contract(self.contract, inherited_policy=policy, expected_sha256=selected),
                        "api", selection["state_path"], forged_result, workflow=workflow)
            finally:
                result_path.write_bytes(saved_result)
            process_end = self.run / "operations" / (operation["id"] + "-process-end.json")
            if process_end.exists():
                original_end = process_end.read_bytes()
                expired = json.loads(original_end)
                expired.update(deadline_expired=True, forced_kill=False)
                process_end.write_text(json.dumps(expired))
                forged_process = copy.deepcopy(selection)
                forged_process["evidence"][0]["operation"]["artifact_hashes"][str(process_end)] = workflow.sha(process_end)
                try:
                    with self.assertRaisesRegex(ValueError, "process evidence differs"):
                        execution.load("autonomous_amendment_evidence").validate(
                            self.contract, workflow.contract(self.contract, inherited_policy=policy, expected_sha256=selected),
                            "api", selection["state_path"], forged_process, workflow=workflow)
                finally:
                    process_end.write_bytes(original_end)
            evidence_path = Path(selection["evidence"][0]["path"])
            original_evidence = evidence_path.read_bytes()
            original_proof = workflow.proof
            def replace_after_proof(*args, **kwargs):
                result = original_proof(*args, **kwargs)
                evidence_path.write_bytes(original_evidence + b" ")
                return result
            try:
                with patch.object(workflow, "proof", side_effect=replace_after_proof):
                    with self.assertRaisesRegex(ValueError, "changed during validation"):
                        execution.load("autonomous_amendment_evidence").validate(
                            self.contract, workflow.contract(self.contract, inherited_policy=policy, expected_sha256=selected),
                            "api", selection["state_path"], selection, workflow=workflow)
            finally:
                evidence_path.write_bytes(original_evidence)
            selected_task = json.loads((self.run / "operations" / (operation["id"] + "-amendment-task.json")).read_text())
            selected_baselines = json.loads(Path(selected_task["protection"]["baselines"]["path"]).read_text())
            selected_file = next(Path(selected_baselines["baseline_dir"]) / name
                for name, state in selected_baselines["states"].items()
                if isinstance(state, dict) and state.get("kind") == "file")
            saved_selected = selected_file.read_bytes()
            selected_file.write_bytes(saved_selected + b" ")
            try:
                with self.assertRaises(ValueError):
                    execution.load("autonomous_amendment_evidence").validate(
                        self.contract, workflow.contract(self.contract, inherited_policy=policy, expected_sha256=selected),
                        "api", selection["state_path"], selection, workflow=workflow)
            finally:
                selected_file.write_bytes(saved_selected)
            if technical_first or retired_first or predispatch_first:
                prior = operation["id"].removesuffix("-retry-1")
                prior_task = self.run / "operations" / (prior + "-amendment-task.json")
                self.assertEqual(workflow.sha(prior_task), operation["artifact_hashes"][str(prior_task)])
                retirement = self.run / "operations" / (prior + "-amendment-retry.json")
                result_record = self.run / "operations" / (prior + "-result.json")
                terminal = retirement if retirement.exists() else result_record
                self.assertEqual(workflow.sha(terminal), operation["artifact_hashes"][str(terminal)])
                if result_record.exists():
                    saved_result = result_record.read_bytes()
                    incomplete = json.loads(saved_result)
                    incomplete.update(exit_code=None, error=None)
                    result_record.write_text(json.dumps(incomplete))
                    inconsistent = copy.deepcopy(selection)
                    inconsistent["evidence"][0]["operation"]["artifact_hashes"][str(result_record)] = workflow.sha(result_record)
                    try:
                        with self.assertRaisesRegex(ValueError, "Prior amendment result differs"):
                            execution.load("autonomous_amendment_evidence").validate(
                                self.contract, workflow.contract(self.contract, inherited_policy=policy, expected_sha256=selected),
                                "api", selection["state_path"], inconsistent, workflow=workflow)
                    finally:
                        result_record.write_bytes(saved_result)
                if retired_first:
                    conflict = self.run / "operations" / (prior + "-intent.json")
                    conflict.write_text("{}")
                    try:
                        with self.assertRaisesRegex(ValueError, "conflicting operation evidence"):
                            execution.load("autonomous_amendment_evidence").validate(
                                self.contract, workflow.contract(self.contract, inherited_policy=policy, expected_sha256=selected),
                                "api", selection["state_path"], selection, workflow=workflow)
                    finally:
                        conflict.unlink()
                prior_record = json.loads(prior_task.read_text())
                baseline_record = json.loads(Path(prior_record["protection"]["baselines"]["path"]).read_text())
                baseline_file = next(Path(baseline_record["baseline_dir"]) / name
                    for name, state in baseline_record["states"].items()
                    if isinstance(state, dict) and state.get("kind") == "file")
                saved_baseline = baseline_file.read_bytes()
                baseline_file.write_bytes(saved_baseline + b" ")
                try:
                    with self.assertRaises(ValueError):
                        execution.load("autonomous_amendment_evidence").validate(
                            self.contract, workflow.contract(self.contract, inherited_policy=policy, expected_sha256=selected),
                            "api", selection["state_path"], selection, workflow=workflow)
                finally:
                    baseline_file.write_bytes(saved_baseline)
                saved_task = prior_task.read_bytes()
                prior_task.write_bytes(saved_task + b" ")
                with self.assertRaises(ValueError):
                    advance_execution()
                prior_task.write_bytes(saved_task)
            forged = copy.deepcopy(selection)
            del forged["evidence"][0]["operation"]
            with self.assertRaisesRegex(ValueError, "lacks its operation"):
                execution.load("autonomous_amendment_evidence").validate(
                    self.contract, workflow.contract(self.contract, inherited_policy=policy, expected_sha256=selected),
                    "api", forged["state_path"], forged, workflow=workflow)
            relocated = self.run / "relocated-amendment-evidence.json"
            relocated.write_bytes(Path(forged["evidence"][0]["path"]).read_bytes())
            forged["evidence"][0]["path"] = str(relocated)
            with self.assertRaisesRegex(ValueError, "lacks its operation"):
                execution.load("autonomous_amendment_evidence").validate(
                    self.contract, workflow.contract(self.contract, inherited_policy=policy, expected_sha256=selected),
                    "api", forged["state_path"], forged, workflow=workflow)
            relocated_with_operation = copy.deepcopy(selection)
            relocated_with_operation["evidence"][0]["path"] = str(relocated)
            self.assertIn(str(relocated), execution.load("autonomous_amendment_evidence").validate(
                self.contract, workflow.contract(self.contract, inherited_policy=policy, expected_sha256=selected),
                "api", selection["state_path"], relocated_with_operation, workflow=workflow))
            intent_path = self.run / "operations" / (operation["id"] + "-intent.json")
            intent = intent_path.read_bytes()
            downgraded = json.loads(intent)
            downgraded.pop("binding_handoff_required")
            downgraded.pop("worker_binding_sha256")
            intent_path.write_text(json.dumps(downgraded))
            try:
                with self.assertRaisesRegex(ValueError, "lacks its operation"):
                    execution.load("autonomous_amendment_evidence").validate(
                        self.contract, workflow.contract(self.contract, inherited_policy=policy, expected_sha256=selected),
                        "api", forged["state_path"], forged, workflow=workflow)
            finally:
                intent_path.write_bytes(intent)
            binding_files = [self.run / "operations" / (operation["id"] + suffix)
                             for suffix in ("-worker-binding.json", "-worker-request.json", "-handoff-complete.json",
                                            "-result.json")]
            saved_bindings = [path.read_bytes() for path in binding_files]
            evidence_record = json.loads(Path(forged["evidence"][0]["path"]).read_text())
            execution_path = Path(evidence_record["amended_execution_path"])
            end_path = self.run / "telemetry" / (operation["id"] + "-end.json")
            execution_bytes, end_bytes = execution_path.read_bytes(), end_path.read_bytes()
            try:
                for path in binding_files:
                    path.unlink()
                intent_path.write_text(json.dumps(downgraded))
                with self.assertRaisesRegex(ValueError, "lacks its operation"):
                    execution.load("autonomous_amendment_evidence").validate(
                        self.contract, workflow.contract(self.contract, inherited_policy=policy, expected_sha256=selected),
                        "api", forged["state_path"], forged, workflow=workflow)
                rewritten = json.loads(execution_bytes)
                rewritten.pop("controller_binding_required")
                execution_path.write_text(json.dumps(rewritten))
                rewritten_end = json.loads(end_bytes)
                rewritten_end["checkpoint_sha256"] = workflow.sha(execution_path)
                end_path.write_text(json.dumps(rewritten_end))
                versioned = workflow.contract(self.contract, inherited_policy=policy, expected_sha256=selected)
                if not getattr(self, "autonomy_overrides", {}).get("amendment_operation_binding"):
                    versioned["autonomy"]["amendment_operation_binding"] = True
                self.assertIs(versioned["autonomy"]["amendment_operation_binding"], True)
                with self.assertRaisesRegex(ValueError, "lacks its operation"):
                    execution.load("autonomous_amendment_evidence").validate(
                        self.contract, versioned, "api", forged["state_path"], forged, workflow=workflow)
                if getattr(self, "autonomy_overrides", {}).get("amendment_operation_binding"):
                    fake_id = "replacement-check"
                    fake_start = self.run / "telemetry" / (fake_id + "-start.json")
                    fake_end = self.run / "telemetry" / (fake_id + "-end.json")
                    old_start = Path(rewritten["phase_start_path"])
                    fake_start_record = json.loads(old_start.read_bytes())
                    fake_start_record["phase_id"] = fake_id
                    fake_start.write_text(json.dumps(fake_start_record))
                    rewritten["phase_start_path"] = str(fake_start)
                    rewritten["phase_start_sha256"] = workflow.sha(fake_start)
                    execution_path.write_text(json.dumps(rewritten))
                    rewritten_end["phase_id"] = fake_id
                    rewritten_end["start_sha256"] = workflow.sha(fake_start)
                    rewritten_end["checkpoint_sha256"] = workflow.sha(execution_path)
                    fake_end.write_text(json.dumps(rewritten_end))
                    try:
                        with self.assertRaisesRegex(ValueError, "invalid operation identity"):
                            execution.load("autonomous_amendment_evidence").validate(
                                self.contract, versioned, "api", forged["state_path"], forged, workflow=workflow)
                    finally:
                        fake_start.unlink()
                        fake_end.unlink()
            finally:
                intent_path.write_bytes(intent)
                execution_path.write_bytes(execution_bytes)
                end_path.write_bytes(end_bytes)
                for path, data in zip(binding_files, saved_bindings):
                    path.write_bytes(data)
            intent_path.unlink()
            try:
                with self.assertRaisesRegex(ValueError, "intent is missing"):
                    execution.load("autonomous_amendment_evidence").validate(
                        self.contract, workflow.contract(self.contract, inherited_policy=policy, expected_sha256=selected),
                        "api", forged["state_path"], forged, workflow=workflow)
            finally:
                intent_path.write_bytes(intent)
            saved_marker = marker.read_bytes()
            marker.write_bytes(saved_marker + b" ")
            with self.assertRaises(ValueError):
                advance_execution()
            marker.write_bytes(saved_marker)
        check_id = Path(check["evidence"]["fix.extra-runtime"]).parent.name
        task_path = self.run / "operations" / (check_id + "-amendment-task.json")
        original_task = task_path.read_bytes()
        changed_task = json.loads(original_task)
        changed_task["protection"]["source"]["fingerprint"] = "0" * 64
        task_path.write_text(json.dumps(changed_task))
        try:
            with self.assertRaises(ValueError):
                advance_execution()
        finally:
            task_path.write_bytes(original_task)
        if assess:
            self.set_response({"requirements_match": True, "criteria": [self.row(), {
                "criterion_id": "fix.extra-runtime", "implementation": "met", "verification": "verified",
                "reason": "Executed the additional requirement", "evidence_paths": [str(check["evidence"]["fix.extra-runtime"])]}]})
            outcome, until = {"status": "running"}, time.monotonic() + 90
            while outcome.get("status") in {"running", "uncertain"} and time.monotonic() < until:
                with execution.runtime.state.controller_binding.scope(self.contract, policy, selected):
                    outcome = auto.advance(*args, verify_models=False)
                if outcome.get("status") in {"running", "uncertain"}:
                    time.sleep(.05)
            self.assertEqual("verified", outcome.get("status"), outcome)
            self.assertEqual("valid", workflow.validate_history(self.contract, "api", inherited_policy=policy,
                                                                  expected_sha256=selected)["status"])
        output = self.run / "operations" / (result["phase_id"] + "-stdout")
        output.write_bytes(output.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            advance_probe()

    def test_bound_checker_proposes_and_replays_actual_command(self):
        self.exercise_command(False)

    def test_controller_bound_amendment_seals_worker_handoff(self):
        self.exercise_command(False, bound=True)

    def test_controller_bound_amendment_seals_prior_failed_attempt(self):
        self.exercise_command(False, technical_first=True, bound=True)

    def test_controller_bound_amendment_seals_prior_retired_worker(self):
        self.exercise_command(False, retired_first=True, bound=True)

    def test_controller_bound_amendment_recovers_confirmed_preflight_failure(self):
        self.exercise_command(False, predispatch_first=True, bound=True)

    def test_failed_check_is_preserved_for_independent_assessment(self):
        self.exercise_command(True)

    def test_invalid_proposal_retries_and_preserves_attempt_history(self):
        self.exercise_command(False, invalid_first=True)

    def test_interrupted_check_is_retried_without_rewriting_first_attempt(self):
        self.exercise_command(False, technical_first=True)

    def test_check_that_overwrites_user_file_preserves_backup_and_stops(self):
        self.exercise_command(False, corrupt_user=True)

    def test_check_finishing_after_attempt_selection_still_checks_source_protection(self):
        with patch.object(execution, "select_attempt", return_value=(0, None)):
            self.exercise_command(False, corrupt_user=True)



class BoundAmendmentAssessmentTests(ProbeRealTests):
    def implement(self):
        self.source.write_text("after\n")
        self.original_proof = self.evidence("fix.ac-1")
        matrix = self.save("matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "correct output",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": [self.original_proof]}]))
        self.move("implemented", matrix_path=matrix, original_agent_id="original-1")
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])

    def test_controller_bound_amendment_reaches_independent_assessment(self):
        self.proof = self.original_proof
        self.exercise_command(False, retired_first=True, bound=True, assess=True)


class VersionedAmendmentTests(ProbeRealTests):
    autonomy_overrides = {"amendment_operation_binding": True}

    def test_persisted_contract_requires_bound_operation(self):
        self.exercise_command(False, bound=True)


@unittest.skipUnless(shutil.which("git"), "Git is unavailable")
class GitCheckProtectionTests(LifecycleFixture, unittest.TestCase):
    def test_git_ignored_user_file_is_preserved(self):
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        (self.repo / ".gitignore").write_text("user-notes.txt\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "source.txt", ".gitignore"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qm", "fixture"], check=True)
        self.move("initialized")
        notes = self.repo / "user-notes.txt"
        notes.write_text("ignored user work\n")
        (self.run / "operations").mkdir(exist_ok=True)
        contract = str(Path(self.contract).resolve())
        value = workflow.contract(contract)
        previous = workflow.history(Path(self.run).resolve() / "api", value)[-1][2]
        protection = auto.load("autonomous_check_protection")
        checkpoint = protection.prepare(contract, value, "api", "git-check-protection", previous,
                                        workflow=workflow, journal=execution.journal)
        notes.write_text("modified\n")
        with self.assertRaises(ValueError):
            protection.verify(contract, value, "api", "git-check-protection", checkpoint,
                              workflow=workflow, journal=execution.journal)
        record = json.loads(Path(checkpoint["baselines"]["path"]).read_text())
        self.assertEqual("ignored user work\n", (Path(record["baseline_dir"]) / "user-notes.txt").read_text())


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([loader.loadTestsFromTestCase(GitCheckProtectionTests),
                               VersionedAmendmentTests("test_persisted_contract_requires_bound_operation"),
                               ProbeRealTests("test_bound_checker_proposes_and_replays_actual_command"),
                               ProbeRealTests("test_controller_bound_amendment_seals_worker_handoff"),
                               ProbeRealTests("test_controller_bound_amendment_seals_prior_failed_attempt"),
                               ProbeRealTests("test_controller_bound_amendment_seals_prior_retired_worker"),
                               ProbeRealTests("test_controller_bound_amendment_recovers_confirmed_preflight_failure"),
                               BoundAmendmentAssessmentTests("test_controller_bound_amendment_reaches_independent_assessment"),
                               ProbeRealTests("test_explicit_proposal_blocker_is_not_retried"),
                               ProbeRealTests("test_failed_check_is_preserved_for_independent_assessment"),
                               ProbeRealTests("test_invalid_proposal_retries_and_preserves_attempt_history"),
                               ProbeRealTests("test_interrupted_check_is_retried_without_rewriting_first_attempt"),
                               ProbeRealTests("test_check_that_overwrites_user_file_preserves_backup_and_stops"),
                               ProbeRealTests("test_check_finishing_after_attempt_selection_still_checks_source_protection"),
                               ProbeRealTests("test_check_protection_preserves_preexisting_unscoped_work")])
