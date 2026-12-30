"""Exercise initial implementation against real lifecycle and artifact helpers."""

import fcntl
from datetime import datetime, timedelta, timezone
import importlib.util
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


HERE = Path(__file__).resolve().parents[2] / "lib"
spec = importlib.util.spec_from_file_location("test_autonomous_implementation", HERE / "autonomous_implementation.py")
implementation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(implementation)


def author_script():
    return '''#!{python}
import json, pathlib, subprocess, sys
prompt = sys.stdin.read()
bound = json.loads(prompt.splitlines()[1])
task_path = bound["task_path"]
task = json.loads(pathlib.Path(task_path).read_text())
evidence = pathlib.Path(task["evidence_dir"])
evidence.mkdir(parents=True, exist_ok=True)
helper = ".agents/workflows/ship-fix/scripts/ship_artifacts.py"
def call(*args):
    result = subprocess.run([sys.executable, "-I", "-B", helper, "--task", task_path, *args],
                            capture_output=True, text=True, check=True)
    return result.stdout.strip()
call("begin-edit", "source.txt")
(pathlib.Path(task["repo_path"]) / "source.txt").write_text("after\\n")
rows = evidence / "rows.json"
rows.write_text(json.dumps([{{"criterion_id":"fix.ac-1", "implementation":"source.txt",
    "assertion":"correct output", "status":"unverified", "reason":"independent acceptance pending", "runs":[]}}]))
matrix = call("matrix", str(rows)).split("matrix: ", 1)[1]
draft = evidence / "draft.json"
draft.write_text(json.dumps({{"task":"implement", "decisions":[], "invariants":[], "files":[],
    "pitfalls":[], "verify":[], "do_not_touch":[], "open_items":[]}}))
call("scope-check")
call("capsule-check", str(draft))
answer = json.dumps({{"status":"done", "matrix":matrix, "capsule":str(draft)}})
for event in [{{"type":"thread.started", "thread_id":"writer-id"}},
              {{"type":"item.completed", "item":{{"type":"agent_message", "text":answer}}}},
              {{"type":"turn.completed", "usage":{{}}}}]: print(json.dumps(event))
'''.format(python=sys.executable)


class AutonomousImplementationTests(LifecycleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.run = self.run.resolve()
        self.contract = str(Path(self.contract).resolve())
        self.project = self.root / "project"
        (self.project / ".agents/workflows").mkdir(parents=True)
        (self.project / ".agents/workflows/ship-fix").symlink_to(HERE.parent, target_is_directory=True)
        (self.project / ".codex/agents").mkdir(parents=True)
        (self.project / ".codex/agents/implementer.toml").write_text(
            'name = "implementer"\ndeveloper_instructions = "Implement"\n')
        self.executable = self.project / "codex"
        self.executable.write_text(author_script())
        self.executable.chmod(0o755)
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 3, "deadline_seconds": 86400}
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_implementation_required": True}
        self.save("contract.json", self.c)
        self.save("run.json", {"schema_version": 2, "run_id": self.run.name, "workflow": "fix", "repos": ["api"],
                               "started_at": "2026-01-01T00:00:00Z", "description": "Fix the original scenario"})

    def finish(self):
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        result = implementation.advance(*args, verify_models=False)
        deadline = time.monotonic() + 300
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            result = implementation.advance(*args, verify_models=False)
        return result

    def bind_observer(self):
        binding = workflow.state.controller_binding.scope(self.contract, (), workflow.sha(self.contract))
        binding.__enter__()
        self.addCleanup(binding.__exit__, None, None, None)

    def prepare_observer_deadline(self):
        started = datetime.now(timezone.utc) - timedelta(minutes=1)
        run_path = self.save("run.json", {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
                                          "repos": ["api"], "started_at": started.isoformat(),
                                          "description": "Fix the original scenario"})
        self.save("operations/scheduler-start.json", {"schema_version": 1, "run_id": self.run.name,
            "contract_path": self.contract, "contract_sha256": workflow.sha(self.contract),
            "run_sha256": workflow.sha(run_path), "started_at": started.isoformat(),
            "deadline_at": (started + timedelta(seconds=self.c["autonomy"]["deadline_seconds"])).isoformat()})

    def test_observe_author_never_dispatches_a_missing_operation(self):
        self.prepare_observer_deadline()
        self.ready()
        state = workflow.history(self.run / "api")[-1][1]
        identifier = "auto-implement-" + workflow.sha(state)
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        lock = self.run / "operations" / "implementation-step.lock"
        self.assertFalse(lock.exists())
        unbound = implementation.advance(*args, verify_models=False, observe_phase_id=identifier)
        self.assertEqual("uncertain", unbound["status"], unbound)
        self.assertFalse(lock.exists())
        self.bind_observer()
        missing_lock = implementation.advance(*args, verify_models=False, observe_phase_id=identifier)
        self.assertEqual("uncertain", missing_lock["status"], missing_lock)
        self.assertFalse(lock.exists())
        lock.parent.mkdir(exist_ok=True)
        lock.touch()
        with lock.open("rb") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            busy = implementation.advance(*args, verify_models=False, observe_phase_id=identifier)
            self.assertEqual("uncertain", busy["status"], busy)
            self.assertEqual("observe", busy["next_action"])
        with patch.object(implementation.phase, "start", side_effect=AssertionError("unexpected dispatch")):
            result = implementation.advance(*args, verify_models=False, observe_phase_id=identifier)
            self.assertEqual("uncertain", result["status"], result)
            self.assertTrue(result["reconciliation_required"])
            with self.assertRaisesRegex(ValueError, "differs from the current"):
                implementation.advance(*args, verify_models=False, observe_phase_id=identifier + "-retry-1")
        self.assertFalse((self.run / "operations" / (identifier + "-task.json")).exists())
        self.assertFalse((self.run / "tasks" / (identifier + ".json")).exists())

    def test_author_dispatch_callback_precedes_worker_creation(self):
        self.ready()
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        captured = []
        def interrupted(identifier):
            captured.append(identifier)
            raise RuntimeError("simulated controller interruption")
        with patch.object(implementation.phase, "start", side_effect=AssertionError("unexpected dispatch")):
            with self.assertRaisesRegex(RuntimeError, "controller interruption"):
                implementation.advance(*args, verify_models=False, before_dispatch=interrupted)
        self.assertEqual(1, len(captured))
        self.assertFalse((self.run / "operations" / (captured[0] + "-task.json")).exists())

    def test_missing_author_executable_does_not_record_a_dispatch(self):
        self.ready()
        self.executable.unlink()
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        with patch.object(implementation.phase, "start", side_effect=AssertionError("unexpected dispatch")):
            with self.assertRaises(FileNotFoundError) as failure:
                implementation.advance(*args, verify_models=False, before_dispatch=lambda _: self.fail("dispatch recorded"))
        self.assertEqual("Selected host executable is missing or not executable", failure.exception.strerror)
        self.assertEqual("api", failure.exception.repo)

    def test_missing_author_executable_after_preparation_does_not_record_dispatch(self):
        self.ready()
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        with patch.object(implementation.phase.agent_operation, "prepare", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                implementation.advance(*args, verify_models=False)
        state = workflow.history(self.run / "api")[-1][1]
        identifier = "auto-implement-" + workflow.sha(state)
        self.assertTrue((self.run / "operations" / (identifier + "-dispatch.json")).exists())
        self.executable.unlink()
        with self.assertRaises(FileNotFoundError):
            implementation.advance(*args, verify_models=False, before_dispatch=lambda _: self.fail("dispatch recorded"))

    def test_observe_author_rejoins_live_operation_and_publishes_handoff(self):
        self.prepare_observer_deadline()
        self.ready()
        self.bind_observer()
        marker, release = self.project / "author-paused", self.project / "author-release"
        self.addCleanup(release.touch)
        pause = ('import time\nmarker=pathlib.Path(' + repr(str(marker)) + ')\n'
                 'release=pathlib.Path(' + repr(str(release)) + ')\nmarker.touch()\n'
                 'while not release.exists(): time.sleep(.02)\n')
        self.executable.write_text(author_script().replace('rows = evidence / "rows.json"',
                                                           pause + 'rows = evidence / "rows.json"'))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        started = implementation.advance(*args, verify_models=False)
        identifier = started["phase_id"]
        deadline = time.monotonic() + 60
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertTrue(marker.exists())
        with patch.object(implementation.phase, "start", side_effect=AssertionError("unexpected dispatch")):
            with patch.object(implementation.phase.agent_operation, "inspect", return_value={"status": "absent"}):
                absent = implementation.advance(*args, verify_models=False, observe_phase_id=identifier)
            self.assertEqual("uncertain", absent["status"], absent)
            self.assertTrue(absent["reconciliation_required"])
            unverified = {"status": "running", "binding_status": "unverified", "binding_reason": "binding changed"}
            with patch.object(implementation.phase.agent_operation, "inspect", return_value=unverified):
                refused = implementation.advance(*args, verify_models=False, observe_phase_id=identifier)
            self.assertEqual("uncertain", refused["status"], refused)
            self.assertTrue(refused["reconciliation_required"])
            observed = implementation.advance(*args, verify_models=False, observe_phase_id=identifier)
            self.assertEqual("running", observed["status"], observed)
            release.touch()
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                operation = implementation.phase.agent_operation.inspect(self.run / "operations", identifier)
                if operation["status"] == "result":
                    break
                time.sleep(.05)
            self.assertEqual("result", operation["status"], operation)
            original_publish = implementation.journal.publish
            class ExpiredClock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return datetime.now(tz) + timedelta(days=2)
            def expire_at_checkpoint(path, value, **kwargs):
                if path.name == "checkpoint.json":
                    callback = kwargs["before_link"]
                    def expire():
                        with patch.object(implementation, "datetime", ExpiredClock):
                            callback()
                    kwargs["before_link"] = expire
                return original_publish(path, value, **kwargs)
            with patch.object(implementation.journal, "publish", side_effect=expire_at_checkpoint):
                with self.assertRaisesRegex(TimeoutError, "deadline"):
                    implementation.advance(*args, verify_models=False, observe_phase_id=identifier)
            self.assertFalse((self.run / "api" / "author" / identifier / "checkpoint.json").exists())
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                observed = implementation.advance(*args, verify_models=False, observe_phase_id=identifier)
                if observed["status"] not in {"running", "uncertain"}:
                    break
                time.sleep(.05)
        self.assertEqual("implemented", observed["status"], observed)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_observe_author_does_not_create_retry_decision_for_another_attempt(self):
        self.prepare_observer_deadline()
        self.ready()
        self.bind_observer()
        first = ('for event in [{"type":"thread.started","thread_id":"first-writer"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 'sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n",
                                                           "prompt = sys.stdin.read()\n" + first))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        identifier = implementation.advance(*args, verify_models=False)["phase_id"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            observed = implementation.advance(*args, verify_models=False, observe_phase_id=identifier)
            if observed.get("status") == "retry-ready":
                break
            time.sleep(.05)
        self.assertEqual("retry-ready", observed.get("status"), observed)
        decision = self.run / "api" / "author" / identifier / "retry-decision.json"
        self.assertFalse(decision.exists())
        with patch.object(implementation.journal, "acquire_repository_locks", side_effect=TimeoutError("busy")), \
             patch.object(implementation.phase, "start", side_effect=AssertionError("unexpected dispatch")):
            waiting = implementation.advance(*args, verify_models=False, enforce_deadline=True)
        self.assertEqual("running", waiting["status"], waiting)
        self.assertIn("repository lock", waiting["reason"])
        self.assertFalse(decision.exists())
        with self.assertRaisesRegex(ValueError, "differs from the current"):
            implementation.advance(*args, verify_models=False, observe_phase_id=identifier + "-retry-1")
        self.assertFalse(decision.exists())

    def test_artifact_helper_retains_active_policy_for_task_and_scope_check(self):
        self.ready()
        private = self.repo / "private"
        private.mkdir()
        (private / "secret").write_text("excluded")
        policy = ((str(self.repo.resolve()), ("private",)),)
        selected = workflow.sha(self.contract)
        contract = Path(self.contract)
        binding = implementation.runtime.state.controller_binding
        with binding.scope(contract, policy, selected):
            value = implementation.workflow.contract(contract)
            previous = implementation.workflow.history(self.run / "api", value)[-1][2]
            task, _ = implementation.prepare_task(self.project, contract, value, "api", previous, "bound-author")
            report = implementation.artifact_helper(self.project, "--task", task, "scope-check")
        self.assertNotIn("private", report)
        self.assertTrue(task.exists())

    def test_artifact_helper_rejects_replaced_selected_contract(self):
        self.ready()
        policy = ((str(self.repo.resolve()), ("private",)),)
        selected = workflow.sha(self.contract)
        contract = Path(self.contract)
        with implementation.runtime.state.controller_binding.scope(contract, policy, selected):
            contract.write_bytes(contract.read_bytes() + b" ")
            with self.assertRaisesRegex(ValueError, "Helper contract changed"):
                implementation.artifact_helper(self.project, "--task", self.run / "missing.json", "scope-check")

    def test_bound_author_phase_seals_worker_binding_with_its_intent(self):
        self.ready()
        contract = Path(self.contract)
        expected = workflow.sha(contract)
        policy = ((str(self.repo.resolve()), ("private",)),)
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        result, until = {"status": "running"}, time.monotonic() + 90
        while result["status"] in {"running", "uncertain"} and time.monotonic() < until:
            with implementation.runtime.state.controller_binding.scope(contract, policy, expected):
                result = implementation.advance(*args, verify_models=False)
            if result["status"] in {"running", "uncertain"}:
                time.sleep(.05)
        self.assertEqual("implemented", result["status"], result)
        identifier = result["phase_id"]
        end = json.loads((self.run / "telemetry" / (identifier + "-end.json")).read_text())
        binding = self.run / "operations" / (identifier + "-worker-binding.json")
        launch = self.run / "operations" / (identifier + "-worker-request.json")
        self.assertEqual(workflow.sha(binding), end["agent_operation_artifact_hashes"][str(binding)])
        self.assertEqual(workflow.sha(launch), end["agent_operation_artifact_hashes"][str(launch)])
        binding.write_bytes(binding.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_author_handoff_advances_and_is_audited(self):
        self.ready()
        result = self.finish()
        self.assertEqual("implemented", result["status"], result)
        event = workflow.history(self.run / "api")[-1][2]
        self.assertEqual("writer-id", event["original_agent_id"])
        self.assertEqual("after\n", self.source.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        state_path = workflow.history(self.run / "api")[-1][1]
        original_state = state_path.read_bytes()
        forged = dict(event)
        forged["original_agent_id"] = "forged-writer"
        state_path.write_text(json.dumps(forged))
        with self.assertRaisesRegex(ValueError, "author binding mismatch"):
            workflow.validate_history(self.contract, "api")
        state_path.write_bytes(original_state)
        checkpoint = next((self.run / "api/author").glob("*/checkpoint.json"))
        draft = Path(json.loads(checkpoint.read_text())["capsule_draft_path"])
        original_draft = draft.read_bytes()
        outside = self.root / "external-draft.json"
        outside.write_bytes(original_draft)
        draft.unlink()
        draft.symlink_to(outside)
        with self.assertRaises((ValueError, OSError)):
            workflow.validate_history(self.contract, "api")
        draft.unlink()
        draft.write_bytes(original_draft)
        self.source.write_text("later work\n")
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        output = self.run / "operations" / (result["phase_id"] + "-stdout")
        output.write_bytes(output.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_historical_audit_reads_sealed_result_while_an_observer_holds_the_lock(self):
        self.ready()
        result = self.finish()
        self.assertEqual("implemented", result["status"], result)
        identifier = result["phase_id"]
        lock = os.open(self.run / "operations" / (identifier + ".lock"), os.O_RDONLY)
        self.addCleanup(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            self.assertEqual("running", implementation.phase.agent_operation.inspect(self.run / "operations", identifier)["status"])
            end = json.loads((self.run / "telemetry" / (identifier + "-end.json")).read_text())
            forged = {**end, "agent_id": "other"}
            with self.assertRaisesRegex(ValueError, "phase end does not bind"):
                implementation.phase.agent_operation.inspect(self.run / "operations", identifier, recorded_end=forged)
            self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
            operation = implementation.phase.agent_operation
            task = operation.load_task(self.run / "operations", identifier, check_live_role=False)
            with patch.object(operation, "load_task", return_value={**task, "prompt": task["prompt"] + " forged"}):
                with self.assertRaisesRegex(ValueError, "task changed during inspection"):
                    operation.inspect(self.run / "operations", identifier, recorded_end=end)
            journal = operation.operation_journal
            original_inspect = journal._inspect_at
            def substituted(parent, operation_id):
                observed = original_inspect(parent, operation_id)
                observed["result"] = {**observed["result"], "exit_code": 1}
                return observed
            with patch.object(journal, "_inspect_at", side_effect=substituted):
                with self.assertRaisesRegex(ValueError, "result changed during inspection"):
                    operation.inspect(self.run / "operations", identifier, recorded_end=end)
            resumed = implementation.phase.finish(self.project, self.contract, identifier, status="passed",
                                                  checkpoint_path=end["checkpoint_path"])
            self.assertEqual("recorded", resumed["status"])
            stdout = self.run / "operations" / (identifier + "-stdout")
            stdout.write_bytes(stdout.read_bytes() + b"tampered")
            with self.assertRaises(ValueError):
                workflow.validate_history(self.contract, "api")
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)

    def test_technical_failure_without_edits_retries_and_seals_prior_attempt(self):
        self.ready()
        marker = self.project / "first-author-attempt"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' for event in [{"type":"thread.started","thread_id":"first-writer"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + first))
        result = self.finish()
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        previous = workflow.history(self.run / "api")[1][1]
        prior = "auto-implement-" + workflow.sha(previous)
        decision = self.run / "api/author" / prior / "retry-decision.json"
        event = workflow.history(self.run / "api")[-1][2]
        self.assertEqual(workflow.sha(decision), event["artifact_hashes"][str(decision)])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        decision.write_bytes(decision.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_technical_failure_with_partial_edits_retries_and_seals_source_lineage(self):
        self.ready()
        marker = self.project / "first-author-attempt"
        inherited = self.project / "retry-inherited"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit", "source.txt")\n'
                 ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                 ' for event in [{"type":"thread.started","thread_id":"first-writer"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n'
                 'assert (pathlib.Path(task["repo_path"]) / "source.txt").read_text() == "partial\\n"\n'
                 'pathlib.Path(' + repr(str(inherited)) + ').touch()\n')
        script = author_script().replace('call("begin-edit", "source.txt")\n', first + 'call("begin-edit", "source.txt")\n', 1)
        self.executable.write_text(script)
        result = self.finish()
        self.assertEqual("implemented", result["status"], result)
        self.assertTrue(inherited.exists())
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        decision = next((self.run / "api/author").glob("*/retry-decision.json"))
        decision.write_bytes(decision.read_bytes() + b" ")
        state_path, event = workflow.history(self.run / "api")[-1][1:]
        event["artifact_hashes"][str(decision)] = workflow.sha(decision)
        state_path.write_text(json.dumps(event))
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_reported_interruption_with_partial_edits_retries(self):
        self.ready()
        marker = self.project / "first-author-attempt"
        inherited = self.project / "retry-inherited"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit", "source.txt")\n'
                 ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                 ' answer=json.dumps({"status":"interrupted","reason":"context ended"})\n'
                 ' for event in [{"type":"thread.started","thread_id":"first-writer"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n'
                 'assert (pathlib.Path(task["repo_path"]) / "source.txt").read_text() == "partial\\n"\n'
                 'pathlib.Path(' + repr(str(inherited)) + ').touch()\n')
        self.executable.write_text(author_script().replace('call("begin-edit", "source.txt")\n', first + 'call("begin-edit", "source.txt")\n', 1))
        result = self.finish()
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertTrue(inherited.exists())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_retry_carries_newly_prepared_files_from_failed_author(self):
        self.ready()
        marker = self.project / "first-author-attempt"
        inherited = self.project / "retry-inherited"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' call("begin-edit", "new-file.txt")\n'
                 ' (pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("partial new file\\n")\n'
                 ' for event in [{"type":"thread.started","thread_id":"first-writer"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n'
                 'assert (pathlib.Path(task["repo_path"]) / "new-file.txt").read_text() == "partial new file\\n"\n'
                 'pathlib.Path(' + repr(str(inherited)) + ').touch()\n')
        self.executable.write_text(author_script().replace('call("begin-edit", "source.txt")\n', first + 'call("begin-edit", "source.txt")\n', 1))
        result = self.finish()
        self.assertEqual("implemented", result["status"], result)
        self.assertTrue(inherited.exists())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_partial_edits_are_preserved_when_technical_budget_is_exhausted(self):
        self.c["autonomy"]["technical_retries"] = 0
        self.save("contract.json", self.c)
        self.ready()
        code = author_script()
        start = code.index('rows = evidence / "rows.json"')
        code = code[:start] + ('answer="not json"\n'
            'for event in [{"type":"thread.started","thread_id":"writer-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n')
        self.executable.write_text(code)
        result = self.finish()
        self.assertEqual("blocked", result["status"], result)
        self.assertIn("technical retries exhausted", result["reason"])
        self.assertEqual("after\n", self.source.read_text())
        self.assertFalse(list((self.run / "operations").glob("auto-implement-*-retry-*-task.json")))

    def test_multiple_partial_attempts_preserve_complete_retry_lineage(self):
        self.ready()
        counter = self.project / "attempt-counter"
        inherited = self.project / "retry-inherited"
        first = ('counter=pathlib.Path(' + repr(str(counter)) + ')\n'
                 'number=int(counter.read_text()) if counter.exists() else 0\n'
                 'counter.write_text(str(number + 1))\n'
                 'if number < 2:\n'
                 ' call("begin-edit", "source.txt")\n'
                 ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial-" + str(number) + "\\n")\n'
                 ' for event in [{"type":"thread.started","thread_id":"first-writer"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n'
                 'assert (pathlib.Path(task["repo_path"]) / "source.txt").read_text() == "partial-1\\n"\n'
                 'pathlib.Path(' + repr(str(inherited)) + ').touch()\n')
        self.executable.write_text(author_script().replace('call("begin-edit", "source.txt")\n', first + 'call("begin-edit", "source.txt")\n', 1))
        result = self.finish()
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(2, result["technical_retries_used"])
        self.assertTrue(inherited.exists())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        decisions = sorted((self.run / "api/author").glob("*/retry-decision.json"))
        self.assertEqual(2, len(decisions))
        decisions[0].write_bytes(decisions[0].read_bytes() + b" ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_nonzero_author_process_is_retried_when_source_is_unchanged(self):
        self.ready()
        marker = self.project / "first-author-process"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n sys.exit(17)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + first))
        result = self.finish()
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_lost_worker_with_no_handoff_retries_after_process_group_exits(self):
        self.ready()
        marker, release = self.project / "first-worker", self.project / "first-release"
        self.addCleanup(release.touch)
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' import os,time\n pathlib.Path(' + repr(str(marker)) + ').write_text(str(os.getppid()))\n'
                 ' while not pathlib.Path(' + repr(str(release)) + ').exists(): time.sleep(.02)\n'
                 ' sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + first))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        implementation.advance(*args, verify_models=False)
        deadline = time.monotonic() + 30
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(marker.exists())
        os.kill(int(marker.read_text()), signal.SIGKILL)
        release.touch()
        result = self.finish()
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_running_retry_with_edits_is_rejoined_without_rechecking_old_source(self):
        self.ready()
        first_marker, edited, release = (self.project / name for name in ("first-attempt", "retry-edited", "retry-release"))
        self.addCleanup(release.touch)
        first = ('if not pathlib.Path(' + repr(str(first_marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(first_marker)) + ').touch()\n'
                 ' for event in [{"type":"thread.started","thread_id":"first-writer"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n')
        pause = ('import time\nmarker=pathlib.Path(' + repr(str(edited)) + ')\n'
                 'release=pathlib.Path(' + repr(str(release)) + ')\nmarker.touch()\n'
                 'while not release.exists(): time.sleep(.02)\n')
        code = author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + first)
        self.executable.write_text(code.replace('rows = evidence / "rows.json"', pause + 'rows = evidence / "rows.json"'))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        deadline = time.monotonic() + 90
        outcome = {"status": "running"}
        while not edited.exists() and time.monotonic() < deadline:
            outcome = implementation.advance(*args, verify_models=False)
            self.assertIn(outcome["status"], {"running", "uncertain"}, outcome)
            time.sleep(.02)
        self.assertTrue(edited.exists(), outcome)
        self.assertEqual("running", implementation.advance(*args, verify_models=False)["status"])
        release.touch()
        result = self.finish()
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_interruption_after_retry_decision_resumes_without_repeating_first_author(self):
        self.ready()
        marker = self.project / "first-author-count"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').write_text("x")\n'
                 ' for event in [{"type":"thread.started","thread_id":"first-writer"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + first))
        real_start = implementation.phase.start
        def interrupted(*args, **kwargs):
            if "-retry-1" in args[2]:
                raise OSError("controller interrupted before retry")
            return real_start(*args, **kwargs)
        with patch.object(implementation.phase, "start", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "before retry"):
                self.finish()
        self.assertTrue(list((self.run / "api/author").glob("*/retry-decision.json")))
        result = self.finish()
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual("x", marker.read_text())
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_partial_retry_decision_survives_controller_interruption(self):
        self.ready()
        marker = self.project / "first-author-count"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').write_text("x")\n'
                 ' call("begin-edit", "source.txt")\n'
                 ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                 ' for event in [{"type":"thread.started","thread_id":"first-writer"},'
                 '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                 '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                 ' sys.exit(0)\n'
                 'assert (pathlib.Path(task["repo_path"]) / "source.txt").read_text() == "partial\\n"\n')
        self.executable.write_text(author_script().replace('call("begin-edit", "source.txt")\n', first + 'call("begin-edit", "source.txt")\n', 1))
        real_start = implementation.phase.start
        def interrupted(*args, **kwargs):
            if "-retry-1" in args[2]:
                raise OSError("controller interrupted before retry")
            return real_start(*args, **kwargs)
        with patch.object(implementation.phase, "start", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "before retry"):
                self.finish()
        self.assertEqual("partial\n", self.source.read_text())
        result = self.finish()
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual("x", marker.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_source_change_after_retry_decision_prevents_new_dispatch(self):
        self.ready()
        events = [{"type": "thread.started", "thread_id": "first-writer"},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": "not json"}},
                  {"type": "turn.completed", "usage": {}}]
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor e in '
                                   + repr(events) + ': print(json.dumps(e))\n')
        real_start = implementation.phase.start
        def interrupted(*args, **kwargs):
            if "-retry-1" in args[2]:
                raise OSError("controller interrupted before retry")
            return real_start(*args, **kwargs)
        with patch.object(implementation.phase, "start", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "before retry"):
                self.finish()
        self.source.write_text("external change\n")
        result = implementation.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
        self.assertEqual("blocked", result["status"], result)
        self.assertIn("changes or an unresolved scope", result["reason"])
        self.assertFalse(list((self.run / "operations").glob("auto-implement-*-retry-*-task.json")))

    def test_explicit_author_blocker_does_not_consume_technical_retries(self):
        self.ready()
        reply = json.dumps({"status": "blocked", "reason": "dependency unavailable"})
        events = [{"type": "thread.started", "thread_id": "writer-id"},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": reply}},
                  {"type": "turn.completed", "usage": {}}]
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor e in '
                                   + repr(events) + ': print(json.dumps(e))\n')
        result = self.finish()
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("dependency unavailable", result["reason"])
        self.assertEqual("before\n", self.source.read_text())
        self.assertFalse(list((self.run / "operations").glob("auto-implement-*-retry-*-task.json")))

    def test_zero_technical_budget_does_not_retry_unchanged_source(self):
        self.c["autonomy"]["technical_retries"] = 0
        self.save("contract.json", self.c)
        self.ready()
        events = [{"type": "thread.started", "thread_id": "writer-id"},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": "not json"}},
                  {"type": "turn.completed", "usage": {}}]
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor e in '
                                   + repr(events) + ': print(json.dumps(e))\n')
        result = self.finish()
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Implementation technical retries exhausted", result["reason"])
        self.assertFalse(list((self.run / "operations").glob("auto-implement-*-retry-*-task.json")))

    def test_later_attempt_cannot_hide_a_missing_earlier_boundary(self):
        self.ready()
        previous = workflow.history(self.run / "api")[-1][1]
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        (operations / ("auto-implement-" + workflow.sha(previous) + "-retry-1-task.json")).write_text("{}")
        with self.assertRaisesRegex(ValueError, "missing earlier boundary"):
            implementation.advance(self.project, self.contract, "api", "codex", str(self.executable), verify_models=False)
        self.assertEqual("before\n", self.source.read_text())

    def test_claude_author_handoff_uses_observed_session(self):
        (self.project / ".claude/agents").mkdir(parents=True)
        (self.project / ".claude/agents/implementer.md").write_text("Implement\n")
        code = self.executable.read_text()
        code = code[:code.index("for event in [")] + (
            'print(json.dumps({"type":"result", "session_id":"claude-writer", '
            '"is_error":False, "result":answer, "usage":{}}))\n')
        self.executable.write_text(code)
        self.ready()
        args = (self.project, self.contract, "api", "claude", str(self.executable))
        outcome = implementation.advance(*args, verify_models=False)
        deadline = time.monotonic() + 40
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = implementation.advance(*args, verify_models=False)
        self.assertEqual("implemented", outcome["status"], outcome)
        self.assertEqual("claude-writer", workflow.history(self.run / "api")[-1][2]["original_agent_id"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_implementation_policy_refuses_an_unbound_author(self):
        self.ready()
        self.source.write_text("after\n")
        matrix = self.save("matrix.json", self.artifact(criteria=[{"criterion_id": "fix.ac-1",
            "implementation": "source.txt", "assertion": "correct output", "status": "unverified",
            "reason": "independent acceptance pending", "evidence_paths": []}]))
        with self.assertRaisesRegex(ValueError, "implementation phase ID"):
            self.move("implemented", matrix_path=matrix, original_agent_id="unobserved")

    def test_author_is_not_dispatched_with_missing_or_mismatched_run_metadata(self):
        self.ready()
        metadata = self.run / "run.json"
        original = metadata.read_bytes()
        metadata.unlink()
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        with self.assertRaises((ValueError, OSError)):
            implementation.advance(*args, verify_models=False)
        invalid = json.loads(original)
        invalid["repos"] = ["other"]
        metadata.write_text(json.dumps(invalid))
        with self.assertRaisesRegex(ValueError, "metadata does not match"):
            implementation.advance(*args, verify_models=False)
        invalid = json.loads(original)
        invalid.pop("description")
        metadata.write_text(json.dumps(invalid))
        with self.assertRaisesRegex(ValueError, "original task description"):
            implementation.advance(*args, verify_models=False)
        self.assertFalse(list((self.run / "operations").glob("*-dispatch.json")))

    def test_author_cannot_return_a_matrix_outside_its_evidence_directory(self):
        external = self.root / "external-matrix.json"
        code = self.executable.read_text().replace('matrix = call("matrix", str(rows)).split("matrix: ", 1)[1]',
            'call("matrix", str(rows))\nmatrix = ' + repr(str(external)))
        self.executable.write_text(code)
        self.ready()
        outcome = self.finish()
        self.assertEqual("blocked", outcome["status"])
        self.assertEqual("invalid-handoff-path", outcome["failure"])
        self.assertEqual(outcome["technical_retries_limit"], outcome["technical_retries_used"])
        self.assertEqual("ready", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertFalse(external.exists())

    def test_invalid_handoff_path_is_retried_with_source_and_auditable_history(self):
        self.ready()
        marker = self.project / "first-invalid-handoff"
        first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                 ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                 ' answer=json.dumps({"status":"done","matrix": "/tmp/outside-matrix.json","capsule":str(draft)})\n'
                 'else:\n'
                 ' assert "PREVIOUS_ATTEMPT" in prompt\n'
                 ' answer=json.dumps({"status":"done","matrix":matrix,"capsule":str(draft)})')
        code = author_script().replace('answer = json.dumps({"status":"done", "matrix":matrix, "capsule":str(draft)})', first)
        code = code.replace('helper = ".agents/workflows/ship-fix/scripts/ship_artifacts.py"',
            'if pathlib.Path(' + repr(str(marker)) + ').exists():\n'
            ' assert (pathlib.Path(task["repo_path"]) / "source.txt").read_text() == "after\\n"\n'
            'helper = ".agents/workflows/ship-fix/scripts/ship_artifacts.py"')
        self.executable.write_text(code)
        outcome = self.finish()
        self.assertEqual("implemented", outcome["status"], outcome)
        self.assertEqual(1, outcome["technical_retries_used"])
        self.assertEqual("after\n", self.source.read_text())
        decision = next((self.run / "api/author").glob("*/retry-decision.json"))
        self.assertEqual("invalid-handoff-path", json.loads(decision.read_text())["failure"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        altered = json.loads(decision.read_text())
        altered["failure"] = "invalid-handoff"
        decision.write_text(json.dumps(altered))
        state_path, event = workflow.history(self.run / "api")[-1][1:]
        event["artifact_hashes"][str(decision)] = workflow.sha(decision)
        state_path.write_text(json.dumps(event))
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_interruption_after_capsule_sealing_reuses_author_and_capsule(self):
        self.ready()
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        outcome = implementation.advance(*args, verify_models=False)
        deadline = time.monotonic() + 30
        with patch.object(implementation.review, "helper", side_effect=OSError("controller interrupted")):
            while time.monotonic() < deadline:
                time.sleep(.02)
                try:
                    outcome = implementation.advance(*args, verify_models=False)
                except OSError as error:
                    self.assertIn("controller interrupted", str(error))
                    break
            else:
                self.fail(f"Implementation did not reach transition: {outcome}")
        self.assertEqual("ready", workflow.history(self.run / "api")[-1][2]["status"])
        outcome = implementation.advance(*args, verify_models=False)
        self.assertEqual("implemented", outcome["status"])
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-implement-*-task.json"))))
        self.assertEqual(1, len(list((Path(outcome["capsule_path"]).parent).glob("*.intent.json"))))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_interruption_before_checkpoint_does_not_close_or_repeat_author(self):
        self.exercise_interruption_before_checkpoint(OSError)

    def test_checkpoint_publication_error_does_not_close_or_repeat_author(self):
        self.exercise_interruption_before_checkpoint(TypeError)

    def test_missing_author_handoff_file_is_blocked(self):
        self.ready()
        script = author_script().replace('answer = json.dumps(', 'draft.unlink()\nanswer = json.dumps(', 1)
        self.executable.write_text(script)
        result = self.finish()
        self.assertEqual("blocked", result["status"], result)
        end = self.run / "telemetry" / (result["phase_id"] + "-end.json")
        self.assertEqual("blocked", json.loads(end.read_text())["status"])

    def test_interruption_after_checkpoint_publication_reuses_original_author(self):
        self.exercise_interruption_before_checkpoint(OSError, after_publication=True)

    def exercise_interruption_before_checkpoint(self, error_type, *, after_publication=False):
        self.ready()
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        outcome = implementation.advance(*args, verify_models=False)
        identifier = outcome["phase_id"]
        original_publish = implementation.publish_once

        def interrupt_checkpoint(contract, path, value, **kwargs):
            if path.name == "checkpoint.json":
                if after_publication:
                    original_publish(contract, path, value, **kwargs)
                raise error_type("controller interrupted")
            return original_publish(contract, path, value, **kwargs)

        deadline = time.monotonic() + 30
        with patch.object(implementation, "publish_once", side_effect=interrupt_checkpoint):
            while time.monotonic() < deadline:
                time.sleep(.02)
                try:
                    outcome = implementation.advance(*args, verify_models=False)
                except error_type as error:
                    self.assertIn("controller interrupted", str(error))
                    break
            else:
                self.fail(f"Implementation did not reach checkpoint: {outcome}")
        self.assertFalse(list((self.run / "telemetry").glob("auto-implement-*-end.json")))
        checkpoint = self.run / "api" / "author" / identifier / "checkpoint.json"
        saved = checkpoint.read_bytes() if after_publication else None
        outcome = implementation.advance(*args, verify_models=False)
        self.assertEqual("implemented", outcome["status"])
        self.assertEqual(identifier, outcome["phase_id"])
        self.assertEqual("writer-id", json.loads((self.run / "telemetry" / (identifier + "-end.json")).read_text())["agent_id"])
        if after_publication:
            self.assertEqual(saved, checkpoint.read_bytes())
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-implement-*-task.json"))))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_changed_draft_is_rejected_before_capsule_publication_on_resume(self):
        self.ready()
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        outcome = implementation.advance(*args, verify_models=False)
        original_helper = implementation.artifact_helper

        def interrupt_capsule(project, *arguments):
            if "capsule" in arguments:
                raise OSError("controller interrupted")
            return original_helper(project, *arguments)

        deadline = time.monotonic() + 30
        with patch.object(implementation, "artifact_helper", side_effect=interrupt_capsule):
            while time.monotonic() < deadline:
                time.sleep(.02)
                try:
                    outcome = implementation.advance(*args, verify_models=False)
                except OSError as error:
                    self.assertIn("controller interrupted", str(error))
                    break
            else:
                self.fail(f"Implementation did not reach capsule publication: {outcome}")
        checkpoint = next((self.run / "api/author").glob("*/checkpoint.json"))
        draft = Path(json.loads(checkpoint.read_text())["capsule_draft_path"])
        original = draft.read_bytes()
        changed = json.loads(original)
        changed["task"] = "different draft"
        draft.write_text(json.dumps(changed))
        with self.assertRaisesRegex(ValueError, "handoff changed after phase end"):
            implementation.advance(*args, verify_models=False)
        self.assertFalse(list((draft.parent / "capsules").glob("*.intent.json")))
        draft.write_bytes(original)
        outcome = implementation.advance(*args, verify_models=False)
        self.assertEqual("implemented", outcome["status"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_completed_author_response_survives_worker_loss(self):
        marker, release = self.project / "author-started", self.project / "release"
        self.addCleanup(release.touch)
        code = self.executable.read_text().replace('call("begin-edit", "source.txt")',
            'call("begin-edit", "source.txt")\nimport time\nmarker=pathlib.Path(' + repr(str(marker)) + ')\n'
            'release=pathlib.Path(' + repr(str(release)) + ')\nmarker.touch()\n'
            'while not release.exists(): time.sleep(.02)')
        self.executable.write_text(code)
        self.ready()
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        started = implementation.advance(*args, verify_models=False)
        deadline = time.monotonic() + 15
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(marker.exists())
        os.kill(started["worker_pid"], signal.SIGKILL)
        release.touch()
        deadline = time.monotonic() + 30
        outcome = {"status": "running"}
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            outcome = implementation.advance(*args, verify_models=False)
        self.assertEqual("implemented", outcome["status"], outcome)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-implement-*-task.json"))))
        end = json.loads((self.run / "telemetry" / (outcome["phase_id"] + "-end.json")).read_text())
        self.assertTrue(any(name.endswith("-process-end.json") for name in end["agent_operation_artifact_hashes"]))

    def test_reported_blocker_retains_partial_edits_without_retrying_author(self):
        code = self.executable.read_text().replace('"status":"done"', '"status":"blocked"')
        self.executable.write_text(code)
        self.ready()
        outcome = self.finish()
        self.assertEqual("blocked", outcome["status"])
        self.assertEqual("after\n", self.source.read_text())
        self.assertEqual("ready", workflow.history(self.run / "api")[-1][2]["status"])
        again = implementation.advance(self.project, self.contract, "api", "codex", str(self.executable),
                                       verify_models=False)
        self.assertEqual("blocked", again["status"])
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-implement-*-task.json"))))


if __name__ == "__main__":
    unittest.main()
