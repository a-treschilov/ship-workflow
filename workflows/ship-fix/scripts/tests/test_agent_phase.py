"""Exercise agent phases through the installed state helper entry point."""

import importlib.util
import fcntl
import json
import os
from pathlib import Path
import signal
import sys
import time
import unittest
from unittest.mock import patch

from lifecycle_fixtures import LifecycleFixture
from lifecycle_context import workflow


MODULE = Path(__file__).resolve().parents[2] / "lib" / "agent_phase.py"
spec = importlib.util.spec_from_file_location("agent_phase", MODULE)
agent_phase = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent_phase)


class AgentPhaseTests(LifecycleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.run = self.run.resolve()
        self.contract = str(Path(self.contract).resolve())
        self.project = self.root / "project"
        self.project.mkdir()
        (self.project / ".agents/workflows").mkdir(parents=True)
        (self.project / ".agents/workflows/ship-fix").symlink_to(MODULE.parents[1], target_is_directory=True)
        (self.project / ".codex/agents").mkdir(parents=True)
        (self.project / ".codex/agents/reviewer.toml").write_text(
            'name = "reviewer"\ndeveloper_instructions = "Review"\n')
        self.executable = self.project / "codex"
        self.executable.write_text(
            '#!' + sys.executable + '\n'
            'import json,sys\n'
            'sys.stdin.read()\n'
            'for event in [{"type":"thread.started","thread_id":"reviewer-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":"review delivered"}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n')
        self.executable.chmod(0o755)

    def test_phase_start_dispatch_and_end_are_idempotent(self):
        args = (self.project, self.contract, "review-1", "review", "api", "codex", str(self.executable), "Review")
        first = agent_phase.start(*args)
        second = agent_phase.start(*args)
        self.assertEqual(first["task"], second["task"])
        deadline = time.monotonic() + 10
        outcome = {"status": "running"}
        while outcome["status"] != "recorded" and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = agent_phase.finish(self.project, self.contract, "review-1", status="passed")
        self.assertEqual("recorded", outcome["status"])
        self.assertEqual("reviewer-id", outcome["phase"]["agent_id"])
        self.assertEqual("passed", outcome["phase"]["status"])
        self.assertEqual(outcome, agent_phase.finish(self.project, self.contract, "review-1", status="passed"))
        with self.assertRaisesRegex(ValueError, "already ended"):
            agent_phase.start(*args)

    def test_missing_executable_blocks_before_publishing_phase_and_can_be_corrected(self):
        backup = self.executable.with_name("saved-codex")
        self.executable.rename(backup)
        args = (self.project, self.contract, "review-1", "review", "api", "codex", str(self.executable), "Review")
        with self.assertRaisesRegex(FileNotFoundError, "missing or not executable"):
            agent_phase.start(*args)
        self.assertFalse((self.run / "operations/review-1-dispatch.json").exists())
        self.assertFalse((self.run / "telemetry/review-1-start.json").exists())
        backup.rename(self.executable)
        agent_phase.start(*args)
        deadline = time.monotonic() + 30
        outcome = {"status": "running"}
        while outcome["status"] != "recorded" and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = agent_phase.finish(self.project, self.contract, "review-1", status="passed")
        self.assertEqual("recorded", outcome["status"])

    def test_missing_result_cannot_close_a_phase_as_passed(self):
        args = (self.project, self.contract, "review-1", "review", "api", "codex", str(self.executable), "Review")
        agent_phase.start(*args)
        directory = Path(self.contract).parent / "operations"
        deadline = time.monotonic() + 10
        observation = {"status": "running"}
        while observation["status"] != "result" and time.monotonic() < deadline:
            time.sleep(.02)
            observation = agent_phase.agent_operation.inspect(directory, "review-1")
        self.assertEqual("result", observation["status"])
        output = directory / "review-1-stdout"
        output.write_text(json.dumps({"invalid": "result"}))
        with self.assertRaises(ValueError):
            agent_phase.finish(self.project, self.contract, "review-1", status="passed")

    def test_phase_helper_refuses_forged_agent_identity(self):
        args = (self.project, self.contract, "review-1", "review", "api", "codex", str(self.executable), "Review")
        task = agent_phase.start(*args)["task"]
        directory = Path(self.contract).parent / "operations"
        deadline = time.monotonic() + 10
        observation = {"status": "running"}
        while observation["status"] != "result" and time.monotonic() < deadline:
            time.sleep(.02)
            observation = agent_phase.agent_operation.inspect(directory, "review-1")
        self.assertEqual("result", observation["status"])
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            agent_phase.helper(self.project, self.contract, "review-1", "phase-end", {
                "phase": "review", "repo": "api", "status": "passed", "agent_id": "wrong-agent",
                "agent_operation_path": task})
        self.assertFalse((self.run / "telemetry/review-1-end.json").exists())

    def test_existing_boundary_does_not_hide_contract_validation_failure(self):
        fields = {"phase": "review", "repo": "api"}
        agent_phase.helper(self.project, self.contract, "review-1", "phase-start", fields)
        Path(self.contract).write_text('{}')
        with self.assertRaisesRegex(ValueError, "Phase helper failed"):
            agent_phase.helper(self.project, self.contract, "review-1", "phase-start", fields)

    def test_resume_after_phase_start_before_task_publication(self):
        args = (self.project, self.contract, "review-1", "review", "api", "codex", str(self.executable), "Review")
        with patch.object(agent_phase.agent_operation, "prepare", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                agent_phase.start(*args)
        self.assertTrue((self.run / "telemetry/review-1-start.json").exists())
        self.assertFalse((self.run / "operations/review-1-task.json").exists())
        agent_phase.start(*args)
        deadline = time.monotonic() + 10
        outcome = {"status": "running"}
        while outcome["status"] != "recorded" and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = agent_phase.finish(self.project, self.contract, "review-1", status="passed")
        self.assertEqual("recorded", outcome["status"])

    def test_role_change_during_preparation_does_not_poison_task(self):
        role = self.project / ".codex/agents/reviewer.toml"
        original = role.read_text()
        prepare = agent_phase.agent_operation.prepare
        args = (self.project, self.contract, "review-1", "review", "api", "codex", str(self.executable), "Review")

        def change_role_then_prepare(*values, **kwargs):
            role.write_text('name = "reviewer"\ndeveloper_instructions = "Changed"\n')
            return prepare(*values, **kwargs)

        with patch.object(agent_phase.agent_operation, "prepare", side_effect=change_role_then_prepare):
            with self.assertRaisesRegex(ValueError, "role changed"):
                agent_phase.start(*args)
        self.assertFalse((self.run / "operations/review-1-role.json").exists())
        self.assertFalse((self.run / "operations/review-1-task.json").exists())
        role.write_text(original)
        agent_phase.start(*args)
        deadline = time.monotonic() + 10
        outcome = {"status": "running"}
        while outcome["status"] != "recorded" and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = agent_phase.finish(self.project, self.contract, "review-1", status="passed")
        self.assertEqual("recorded", outcome["status"])

    def test_completed_operation_can_be_sealed_after_role_changes(self):
        args = (self.project, self.contract, "review-1", "review", "api", "codex", str(self.executable), "Review")
        agent_phase.start(*args)
        directory = Path(self.contract).parent / "operations"
        deadline = time.monotonic() + 10
        observation = {"status": "running"}
        while observation["status"] != "result" and time.monotonic() < deadline:
            time.sleep(.02)
            observation = agent_phase.agent_operation.inspect(directory, "review-1")
        self.assertEqual("result", observation["status"])
        (self.project / ".codex/agents/reviewer.toml").unlink()
        outcome = agent_phase.finish(self.project, self.contract, "review-1", status="passed")
        self.assertEqual("recorded", outcome["status"])
        self.assertIn(str(directory / "review-1-role.json"), outcome["phase"]["agent_operation_artifact_hashes"])

    def test_preflight_role_change_is_recorded_without_starting_agent(self):
        locks = agent_phase.journal.repository_locks.paths([str(self.repo)], write=False)
        agent_phase.journal.repository_locks.directory(create=True)
        lock_fd = os.open(locks[0]["path"], os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock_fd)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        args = (self.project, self.contract, "review-1", "review", "api", "codex", str(self.executable), "Review")
        agent_phase.start(*args)
        directory = Path(self.contract).parent / "operations"
        deadline = time.monotonic() + 5
        while agent_phase.journal.inspect(directory, "review-1")["status"] != "running" and time.monotonic() < deadline:
            time.sleep(.02)
        (self.project / ".codex/agents/reviewer.toml").write_text(
            'name = "reviewer"\ndeveloper_instructions = "Changed"\n')
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        deadline = time.monotonic() + 10
        outcome = {"status": "running"}
        while outcome["status"] != "recorded" and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = agent_phase.finish(self.project, self.contract, "review-1", status="failed")
        self.assertEqual("recorded", outcome["status"])
        self.assertEqual("process-failed", outcome["observation"]["status"])
        self.assertIn("Agent preflight failed", outcome["observation"]["process"]["error"])
        self.assertIsNone(outcome["phase"].get("agent_id"))

    def test_unrelated_open_phase_is_not_claimed(self):
        agent_phase.helper(self.project, self.contract, "review-1", "phase-start", {"phase": "review", "repo": "api"})
        with self.assertRaisesRegex(ValueError, "without an agent dispatch"):
            agent_phase.start(self.project, self.contract, "review-1", "review", "api", "codex",
                              str(self.executable), "Review")

    def test_agent_reported_blocker_cannot_be_recorded_as_success(self):
        text = self.executable.read_text()
        self.executable.write_text(text.replace('"review delivered"', "'{\\\"status\\\": \\\"blocked\\\"}'"))
        args = (self.project, self.contract, "review-1", "review", "api", "codex", str(self.executable), "Review")
        agent_phase.start(*args)
        directory = Path(self.contract).parent / "operations"
        deadline = time.monotonic() + 10
        observation = {"status": "running"}
        while observation["status"] != "result" and time.monotonic() < deadline:
            time.sleep(.02)
            observation = agent_phase.agent_operation.inspect(directory, "review-1")
        self.assertEqual("result", observation["status"])
        with self.assertRaisesRegex(ValueError, "incomplete phase"):
            agent_phase.finish(self.project, self.contract, "review-1", status="passed")
        self.assertEqual("recorded", agent_phase.finish(self.project, self.contract, "review-1", status="blocked")["status"])

    def test_failed_process_preserves_observed_agent_identity(self):
        self.executable.write_text(
            '#!' + sys.executable + '\n'
            'import json,sys\n'
            'sys.stdin.read()\n'
            'print(json.dumps({"type":"thread.started","thread_id":"reviewer-id"}))\n'
            'sys.exit(7)\n')
        args = (self.project, self.contract, "review-1", "review", "api", "codex", str(self.executable), "Review")
        agent_phase.start(*args)
        directory = Path(self.contract).parent / "operations"
        deadline = time.monotonic() + 10
        observation = {"status": "running"}
        while observation["status"] != "process-failed" and time.monotonic() < deadline:
            time.sleep(.02)
            observation = agent_phase.agent_operation.inspect(directory, "review-1")
        self.assertEqual("process-failed", observation["status"])
        self.assertEqual("reviewer-id", observation["session_id"])
        end = agent_phase.finish(self.project, self.contract, "review-1", status="failed")
        self.assertEqual("reviewer-id", end["phase"]["agent_id"])
        self.assertEqual("failed", end["phase"]["status"])

    def test_incomplete_successful_process_preserves_observed_agent_identity(self):
        self.executable.write_text(
            '#!' + sys.executable + '\n'
            'import json,sys\n'
            'sys.stdin.read()\n'
            'print(json.dumps({"type":"thread.started","thread_id":"reviewer-id"}))\n')
        args = (self.project, self.contract, "review-1", "review", "api", "codex", str(self.executable), "Review")
        agent_phase.start(*args)
        directory = Path(self.contract).parent / "operations"
        deadline = time.monotonic() + 10
        observation = {"status": "running"}
        while observation["status"] != "invalid-result" and time.monotonic() < deadline:
            time.sleep(.02)
            observation = agent_phase.agent_operation.inspect(directory, "review-1")
        self.assertEqual("invalid-result", observation["status"])
        self.assertEqual("reviewer-id", observation["session_id"])
        end = agent_phase.finish(self.project, self.contract, "review-1", status="failed")
        self.assertEqual("reviewer-id", end["phase"]["agent_id"])

    def test_completed_response_after_worker_crash_is_bound_to_phase(self):
        started = self.root / "agent-started"
        release = self.root / "agent-release"
        self.addCleanup(lambda: release.touch())
        self.executable.write_text(
            '#!' + sys.executable + '\n'
            'import json,pathlib,sys,time\n'
            'sys.stdin.read()\n'
            'for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":"done"}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(e),flush=True)\n'
            'pathlib.Path(' + repr(str(started)) + ').touch()\n'
            'p=pathlib.Path(' + repr(str(release)) + ')\n'
            'while not p.exists(): time.sleep(.02)\n')
        args = (self.project, self.contract, "review-1", "review", "api", "codex", str(self.executable), "Review")
        worker = agent_phase.start(*args)
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(started.exists())
        os.kill(worker["worker_pid"], signal.SIGKILL)
        release.touch()
        deadline = time.monotonic() + 10
        outcome = {"status": "running"}
        while outcome["status"] != "recorded" and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = agent_phase.finish(self.project, self.contract, "review-1", status="passed")
        self.assertEqual("recorded", outcome["status"])
        self.assertEqual("recovered-result", outcome["observation"]["status"])
        self.assertIsNone(outcome["observation"]["process"]["exit_code"])
        seals = outcome["phase"]["agent_operation_artifact_hashes"]
        self.assertIn(str(self.run / "operations/review-1-process-end.json"), seals)
        workflow.agent_operation_seals(self.contract, workflow.contract(self.contract), outcome["phase"])
        output = self.run / "operations/review-1-stdout"
        output.write_bytes(output.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "artifact changed"):
            workflow.agent_operation_seals(self.contract, workflow.contract(self.contract), outcome["phase"])

    def test_repo_repair_transition_seals_agent_operation(self):
        self.enable_policy()
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "null returns wrong result", "verification_expectation": "assert output",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "empirical"}
        self.move("needs-fix", review_path=self.review([finding]))
        previous_path, previous = workflow.history(self.run / "api")[-1][1:]
        (self.project / ".codex/agents/implementer.toml").write_text(
            'name = "implementer"\ndeveloper_instructions = "Implement"\n')
        self.executable.write_text(
            '#!' + sys.executable + '\n'
            'import json,pathlib,sys\n'
            'sys.stdin.read()\n'
            'pathlib.Path(' + repr(str(self.source)) + ').write_text("fixed\\n")\n'
            'for e in [{"type":"thread.started","thread_id":"original-1"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":json.dumps({"status":"done"})}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n')
        fields = {"action": "review-fix", "agent_id": "original-1", "round": previous["latest_review_round"],
                  "previous_state_path": str(previous_path), "previous_state_sha256": workflow.sha(previous_path)}
        agent_phase.start(self.project, self.contract, "fix-1", "review-fix", "api", "codex", str(self.executable),
                          "Fix the finding", session_id="original-1", phase_fields=fields)
        deadline = time.monotonic() + 15
        outcome = {"status": "running"}
        while outcome["status"] != "recorded" and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = agent_phase.finish(self.project, self.contract, "fix-1", status="passed")
        self.assertEqual("recorded", outcome["status"])
        proof = self.evidence("fix.ac-1")
        proof_record = json.loads(Path(proof).read_text())
        proof_record["claims"] = [{"id": "api-1", "assertion": "observable fix verified"}]
        self.save(Path(proof).name, proof_record)
        applied = self.save("applied.json", self.artifact(round=1, applied=[{
            "id": "api-1", "verified": "observable output checked", "verification_kind": "empirical",
            "evidence_paths": [proof]}], failed=[], skipped=[]))
        event = self.move("edited-unverified", action="review-fix", repair_phase_id="fix-1", applied_path=applied)
        output = str(self.run / "operations/fix-1-stdout")
        self.assertEqual(workflow.sha(output), event["artifact_hashes"][output])
        Path(output).write_bytes(Path(output).read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "[Ss]eal|[Hh]ash|[Cc]hanged"):
            workflow.validate_history(self.contract, "api")

    def test_autonomous_implementation_rechecks_ready_source_after_repository_lock(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 3, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.ready()
        (self.project / ".codex/agents/implementer.toml").write_text(
            'name = "implementer"\ndeveloper_instructions = "Implement"\n')
        marker = self.project / "must-not-run"
        self.executable.write_text('#!' + sys.executable + '\nimport pathlib\npathlib.Path('
                                   + repr(str(marker)) + ').touch()\n')
        args = (self.project, self.contract, "implement-1", "implement", "api", "codex", str(self.executable),
                "Implement")
        with self.assertRaisesRegex(ValueError, "state anchor differs"):
            agent_phase.start(self.project, self.contract, "unbound", "implement", "api", "codex",
                              str(self.executable), "Implement", phase_fields={"previous_state_sha256": "0" * 64})
        previous = workflow.history(self.run / "api")[-1][1]
        fields = {"previous_state_path": str(previous), "previous_state_sha256": workflow.sha(previous)}
        locks = agent_phase.journal.repository_locks.paths([str(self.repo)], write=True)
        agent_phase.journal.repository_locks.directory(create=True)
        fd = os.open(locks[0]["path"], os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        agent_phase.start(*args)
        recorded, _ = agent_phase.journal.read(self.run / "telemetry/implement-1-start.json")
        self.assertEqual(fields["previous_state_sha256"], recorded["previous_state_sha256"])
        task, _ = agent_phase.journal.read(self.run / "operations/implement-1-task.json")
        self.assertEqual(str(self.repo), task["argv"][task["argv"].index("--add-dir") + 1])
        directory = Path(self.contract).parent / "operations"
        deadline = time.monotonic() + 10
        while agent_phase.journal.inspect(directory, "implement-1")["status"] != "running" and time.monotonic() < deadline:
            time.sleep(.02)
        self.source.write_text("changed while waiting\n")
        fcntl.flock(fd, fcntl.LOCK_UN)
        deadline = time.monotonic() + 15
        outcome = {"status": "running"}
        while outcome["status"] != "recorded" and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = agent_phase.finish(self.project, self.contract, "implement-1", status="failed")
        self.assertEqual("recorded", outcome["status"])
        self.assertEqual("process-failed", outcome["observation"]["status"])
        self.assertIn("source changed", outcome["observation"]["process"]["error"])
        self.assertFalse(marker.exists())

    def test_autonomous_checker_binds_gates_passed_state_and_rechecks_after_lock(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 3, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        (self.project / ".codex/agents/plan-checker.toml").write_text(
            'name = "plan-checker"\ndeveloper_instructions = "Check independently"\n')
        marker = self.project / "checker-must-not-run"
        self.executable.write_text('#!' + sys.executable + '\nimport pathlib\npathlib.Path('
                                   + repr(str(marker)) + ').touch()\n')
        locks = agent_phase.journal.repository_locks.paths([str(self.repo)], write=True)
        agent_phase.journal.repository_locks.directory(create=True)
        fd = os.open(locks[0]["path"], os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        args = (self.project, self.contract, "checker-1", "checker", "api", "codex", str(self.executable), "Assess")
        agent_phase.start(*args, phase_fields={"review_source_policy": "bound"})
        start, _ = agent_phase.journal.read(self.run / "telemetry/checker-1-start.json")
        previous = workflow.history(self.run / "api")[-1][1]
        self.assertEqual(workflow.sha(previous), start["previous_state_sha256"])
        self.assertEqual("bound", start["review_source_policy"])
        self.source.write_text("changed while waiting\n")
        fcntl.flock(fd, fcntl.LOCK_UN)
        deadline = time.monotonic() + 15
        outcome = {"status": "running"}
        while outcome["status"] != "recorded" and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = agent_phase.finish(self.project, self.contract, "checker-1", status="failed")
        self.assertEqual("recorded", outcome["status"], outcome)
        self.assertEqual("process-failed", outcome["observation"]["status"])
        self.assertIn("source changed", outcome["observation"]["process"]["error"])
        self.assertFalse(marker.exists())

    def test_autonomous_checker_records_matching_source_at_both_boundaries(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 3, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        (self.project / ".codex/agents/plan-checker.toml").write_text(
            'name = "plan-checker"\ndeveloper_instructions = "Check independently"\n')
        agent_phase.start(self.project, self.contract, "checker-1", "checker", "api", "codex", str(self.executable), "Assess",
                          phase_fields={"review_source_policy": "bound"})
        deadline = time.monotonic() + 15
        outcome = {"status": "running"}
        while outcome["status"] != "recorded" and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = agent_phase.finish(self.project, self.contract, "checker-1", status="passed")
        self.assertEqual("recorded", outcome["status"], outcome)
        start, _ = agent_phase.journal.read(self.run / "telemetry/checker-1-start.json")
        end = outcome["phase"]
        self.assertEqual(start["review_source"]["state_sha256"], end["review_source"]["state_sha256"])
        self.assertEqual(start["review_source"]["manifest"]["fingerprint"], end["review_source"]["manifest"]["fingerprint"])

    def test_autonomous_implementation_refuses_source_changed_after_preflight(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 3, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.ready()
        (self.project / ".codex/agents/implementer.toml").write_text(
            'name = "implementer"\ndeveloper_instructions = "Implement"\n')
        self.source.write_text("unrecorded edit after preflight\n")
        with self.assertRaisesRegex(ValueError, "source changed after preflight"):
            agent_phase.start(self.project, self.contract, "implement-stale", "implement", "api", "codex",
                              str(self.executable), "Implement")
        self.assertFalse((self.run / "telemetry/implement-stale-start.json").exists())
        self.assertFalse((self.run / "operations/implement-stale-task.json").exists())

    def test_autonomous_implementation_requires_completed_preflight(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 3, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        (self.project / ".codex/agents/implementer.toml").write_text(
            'name = "implementer"\ndeveloper_instructions = "Implement"\n')
        with self.assertRaisesRegex(ValueError, "current ready state"):
            agent_phase.start(self.project, self.contract, "implement-no-preflight", "implement", "api", "codex",
                              str(self.executable), "Implement")
        self.assertFalse((self.run / "telemetry/implement-no-preflight-start.json").exists())

    def test_required_implementation_phase_cannot_pass_without_checkpoint(self):
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_implementation_required": True}
        self.save("contract.json", self.c)
        self.ready()
        (self.project / ".codex/agents/implementer.toml").write_text(
            'name = "implementer"\ndeveloper_instructions = "Implement"\n')
        agent_phase.start(self.project, self.contract, "implement-no-checkpoint", "implement", "api", "codex",
                          str(self.executable), "Implement")
        directory = Path(self.contract).parent / "operations"
        deadline = time.monotonic() + 15
        observation = {"status": "running"}
        while observation["status"] != "result" and time.monotonic() < deadline:
            time.sleep(.02)
            observation = agent_phase.agent_operation.inspect(directory, "implement-no-checkpoint")
        self.assertEqual("result", observation["status"])
        with self.assertRaises(ValueError):
            agent_phase.finish(self.project, self.contract, "implement-no-checkpoint", status="passed")
        self.assertFalse((self.run / "telemetry/implement-no-checkpoint-end.json").exists())


if __name__ == "__main__":
    unittest.main()
