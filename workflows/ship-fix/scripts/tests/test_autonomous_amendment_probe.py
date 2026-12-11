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


class ProbeDecodeTests(unittest.TestCase):
    def test_requires_exact_approved_criteria_and_argv(self):
        entry = {"criterion_id": "one", "argv": ["python3", "-m", "unittest"], "reason": "Exercise behavior"}
        self.assertEqual({"checks": [entry]}, probe.decode(json.dumps({"checks": [entry]}), {"one"}))
        for checks in ([], [entry, entry], [{**entry, "criterion_id": "other"}],
                       [{**entry, "argv": "python3 -m unittest"}], [{**entry, "argv": ["python3", "a\0b"]}]):
            with self.subTest(checks=checks), self.assertRaises(ValueError):
                probe.decode(json.dumps({"checks": checks}), {"one"})

    def test_exact_approved_command_cannot_be_substituted(self):
        proposal = {"checks": [{"criterion_id": "one", "argv": ["python3", "-m", "unittest"], "reason": "Check"}]}
        self.assertEqual(proposal, probe.validate_commands(proposal, [{"id": "one", "argv": ["python3", "-m", "unittest"]}]))
        with self.assertRaises(ValueError):
            probe.validate_commands(proposal, [{"id": "one", "argv": ["python3", "-m", "pytest"]}])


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

    def test_execution_retries_only_observed_technical_failures(self):
        value = workflow.contract(self.contract)
        events = workflow.history(self.run / "api", value)
        state_hash = workflow.sha(events[-1][1])
        entry = {"criterion_id": "fix.extra-runtime", "argv": [sys.executable, "-c", "pass"], "reason": "Check"}
        checkpoint = {"source": {}, "baselines": {}}
        identifier, _, _, argv = execution.parameters(Path(self.contract), "api", state_hash, entry, checkpoint=checkpoint)
        locks = workflow.repo_handoffs.consumer_locks(value, "api", workflow=workflow, journal=execution.journal)
        intent = {"argv": argv, "cwd": str(self.project), "stdin_sha256": None,
                  "locks": locks, "policy_contract": self.contract}
        failed = {"status": "finished", "intent": intent, "result": {"exit_code": None}}
        task_exists = lambda path: path.name == identifier + "-amendment-task.json"
        with patch.object(execution.journal, "inspect", side_effect=[failed, {"status": "absent"}]), \
             patch.object(execution.probe.phase, "artifact_exists", side_effect=task_exists), \
             patch.object(execution.journal, "read", return_value=({"protection": checkpoint}, "hash")), \
             patch.object(execution.protection, "verify", return_value=[]):
            attempt, stopped = execution.select_attempt(self.project, Path(self.contract), value, "api",
                events[-1][2], state_hash, entry, locks)
        self.assertEqual((1, None), (attempt, stopped))
        uncertain = {"status": "uncertain", "intent": intent, "process": {"status": "unconfirmed"}}
        with patch.object(execution.journal, "inspect", return_value=uncertain), \
             patch.object(execution.probe.phase, "artifact_exists", side_effect=task_exists), \
             patch.object(execution.journal, "read", return_value=({"protection": checkpoint}, "hash")):
            attempt, stopped = execution.select_attempt(self.project, Path(self.contract), value, "api",
                events[-1][2], state_hash, entry, locks)
        self.assertEqual((0, None), (attempt, stopped))
        limited = copy.deepcopy(value)
        limited["autonomy"]["technical_retries"] = 0
        with patch.object(execution.journal, "inspect", return_value=failed), \
             patch.object(execution.probe.phase, "artifact_exists", side_effect=task_exists), \
             patch.object(execution.journal, "read", return_value=({"protection": checkpoint}, "hash")), \
             patch.object(execution.protection, "verify", return_value=[]):
            attempt, stopped = execution.select_attempt(self.project, Path(self.contract), limited, "api",
                events[-1][2], state_hash, entry, locks)
        self.assertEqual(0, attempt)
        self.assertEqual("blocked", stopped["status"])
        forged = {**failed, "intent": {**intent, "argv": ["unexpected"]}}
        with patch.object(execution.journal, "inspect", return_value=forged), \
             patch.object(execution.probe.phase, "artifact_exists", side_effect=task_exists), \
             patch.object(execution.journal, "read", return_value=({"protection": checkpoint}, "hash")), \
             self.assertRaises(ValueError):
            execution.select_attempt(self.project, Path(self.contract), value, "api",
                                     events[-1][2], state_hash, entry, locks)
        with patch.object(execution.journal, "inspect", return_value=failed), \
             patch.object(execution.probe.phase, "artifact_exists", side_effect=task_exists), \
             patch.object(execution.journal, "read", return_value=({"protection": {"source": {"changed": True}, "baselines": {}}}, "hash")), \
             self.assertRaises(ValueError):
            execution.select_attempt(self.project, Path(self.contract), value, "api",
                                     events[-1][2], state_hash, entry, locks)
        self.assertTrue(identifier.startswith("auto-amendment-check-"))


    def exercise_command(self, fails, invalid_first=False, technical_first=False, corrupt_user=False):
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
        deadline, result = time.monotonic() + 180, {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = probe.advance(*args, verify_models=False)
            time.sleep(.02)
        self.assertEqual("ready", result["status"], result)
        self.assertEqual([entry], result["checks"])
        self.assertEqual(1 if invalid_first else 0, result["technical_retries_used"])
        self.assertEqual(result, probe.advance(*args, verify_models=False))
        if technical_first:
            installed = self.project / ".agents/workflows/ship-fix"
            saved = installed.with_name("ship-fix-saved")
            installed.rename(saved)
            try:
                (installed / "scripts").mkdir(parents=True)
                (installed / "scripts/ship_state.py").symlink_to(saved.resolve() / "scripts/ship_state.py")
                first = execution.advance(*args, verify_models=False)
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
            check = execution.advance(*args, verify_models=False)
            time.sleep(.02)
        if corrupt_user:
            self.assertEqual("blocked", check["status"], check)
            self.assertIn("source protection failed", check["reason"])
            record = json.loads(Path(check["protection"]["path"]).read_text())
            self.assertEqual("user work\n", (Path(record["baseline_dir"]) / "user-notes.txt").read_text())
            return
        self.assertEqual("ready", check["status"], check)
        if technical_first:
            self.assertIn("-retry-1/", check["evidence"]["fix.extra-runtime"])
        evidence = json.loads(Path(check["evidence"]["fix.extra-runtime"]).read_text())
        self.assertEqual("failed" if fails else "passed", evidence["status"])
        self.assertEqual(check, execution.advance(*args, verify_models=False))
        check_id = Path(check["evidence"]["fix.extra-runtime"]).parent.name
        task_path = self.run / "operations" / (check_id + "-amendment-task.json")
        original_task = task_path.read_bytes()
        changed_task = json.loads(original_task)
        changed_task["protection"]["source"]["fingerprint"] = "0" * 64
        task_path.write_text(json.dumps(changed_task))
        try:
            with self.assertRaises(ValueError):
                execution.advance(*args, verify_models=False)
        finally:
            task_path.write_bytes(original_task)
        output = self.run / "operations" / (result["phase_id"] + "-stdout")
        output.write_bytes(output.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            probe.advance(*args, verify_models=False)

    def test_bound_checker_proposes_and_replays_actual_command(self):
        self.exercise_command(False)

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
    return unittest.TestSuite([loader.loadTestsFromTestCase(ProbeDecodeTests),
                               loader.loadTestsFromTestCase(GitCheckProtectionTests),
                               ProbeRealTests("test_bound_checker_proposes_and_replays_actual_command"),
                               ProbeRealTests("test_explicit_proposal_blocker_is_not_retried"),
                               ProbeRealTests("test_failed_check_is_preserved_for_independent_assessment"),
                               ProbeRealTests("test_invalid_proposal_retries_and_preserves_attempt_history"),
                               ProbeRealTests("test_interrupted_check_is_retried_without_rewriting_first_attempt"),
                               ProbeRealTests("test_check_that_overwrites_user_file_preserves_backup_and_stops"),
                               ProbeRealTests("test_check_protection_preserves_preexisting_unscoped_work"),
                               ProbeRealTests("test_execution_retries_only_observed_technical_failures")])
