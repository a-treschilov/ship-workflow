"""Exercise the durable host dispatch using local fake CLI processes."""

import fcntl
import importlib.util
import os
from pathlib import Path
import sys
import json
import time
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


MODULE = Path(__file__).resolve().parents[2] / "lib" / "agent_operation.py"
spec = importlib.util.spec_from_file_location("agent_operation", MODULE)
agent_operation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent_operation)


class AgentOperationTests(unittest.TestCase):
    def test_failed_check_gate_dispatch_requires_auditable_history(self):
        phase = {"phase": "gate-fix", "slice_id": "a", "repo": "api", "slice_repair_source": {"gate_failure": {}}}
        contract = {"telemetry_policy": {"agent_slice_implementation_required": True}}
        task = {"role": "implementer", "contract_path": "/run/contract.json", "contract_sha256": "contract-hash",
                "phase_start_path": "/run/phase.json", "phase_start_sha256": "phase-hash"}
        fake_workflow = SimpleNamespace(contract=lambda _: contract, read_policy=Mock(return_value=()),
                                        validate_history=Mock(side_effect=ValueError("history cannot be audited")))
        fake_spec = SimpleNamespace(loader=SimpleNamespace(exec_module=lambda _: None))
        def read(path):
            return (phase, "phase-hash") if str(path) == task["phase_start_path"] else (contract, "contract-hash")
        with patch.object(agent_operation.runtime_access.state, "contract_read_policy", return_value=()), \
             patch.object(agent_operation.runtime_access.state, "guard_excluded_paths"), \
             patch.object(agent_operation.runtime_access.state, "guarded_exists", return_value=False), \
             patch.object(agent_operation.runtime_access, "guard"), \
             patch.object(agent_operation.operation_journal, "read", side_effect=read), \
             patch.object(agent_operation.importlib.util, "spec_from_file_location", return_value=fake_spec), \
             patch.object(agent_operation.importlib.util, "module_from_spec", return_value=fake_workflow):
            with self.assertRaisesRegex(ValueError, "history cannot be audited"):
                agent_operation.verify_repair_source(task)
            fake_workflow.validate_history.assert_called_once()

    def test_existing_failed_check_author_operation_requires_valid_start(self):
        phase = {"phase": "review-fix", "action": "integration-fix", "slice_id": "a", "repo": "api",
                 "integration_checkpoint_path": "/run/checkpoint.json"}
        contract = {"telemetry_policy": {"agent_slice_implementation_required": True}}
        task = {"role": "implementer", "contract_path": "/run/contract.json", "contract_sha256": "contract-hash",
                "phase_start_path": "/run/phase.json", "phase_start_sha256": "phase-hash"}
        fake_workflow = SimpleNamespace(contract=lambda _: contract,
            guarded_load=Mock(side_effect=[{"authorization_path": "/run/auth.json"},
                                           {"kind": "autonomous-slice-failed-check-v2"}]))
        fake_spec = SimpleNamespace(loader=SimpleNamespace(exec_module=lambda _: None))
        verifier = SimpleNamespace(validate_start=Mock(side_effect=ValueError("invalid author start")))
        def read(path):
            return (phase, "phase-hash") if str(path) == task["phase_start_path"] else (contract, "contract-hash")
        with patch.object(agent_operation.runtime_access.state, "contract_read_policy", return_value=()), \
             patch.object(agent_operation.runtime_access.state, "guard_excluded_paths"), \
             patch.object(agent_operation.runtime_access.state, "guarded_exists", return_value=False), \
             patch.object(agent_operation.runtime_access, "guard"), \
             patch.object(agent_operation.operation_journal, "read", side_effect=read), \
             patch.object(agent_operation.importlib.util, "spec_from_file_location", return_value=fake_spec), \
             patch.object(agent_operation.importlib.util, "module_from_spec", return_value=fake_workflow), \
             patch.object(agent_operation, "load", return_value=verifier):
            with self.assertRaisesRegex(ValueError, "invalid author start"):
                agent_operation.verify_repair_source(task)
        verifier.validate_start.assert_called_once()

    def test_changed_task_is_rejected_before_inspecting_its_inputs(self):
        changed = {"cwd": "/excluded"}
        with patch.object(agent_operation.runtime_access, "guard") as guard, \
             patch.object(agent_operation.operation_journal, "operation_paths"), \
             patch.object(agent_operation.operation_journal, "read", return_value=(changed, "hash")):
            with self.assertRaisesRegex(ValueError, "changed before its inputs"):
                agent_operation.load_task(Path("/run/operations"), "checker", check_live_role=False,
                                          expected_task={"cwd": "/allowed"})
        self.assertEqual(1, guard.call_count)

    def test_missing_executable_only_blocks_a_new_operation(self):
        task = {"argv": ["/missing-host"], "cwd": "/", "prompt": "review", "locks": [],
                "contract_path": "/run/contract.json", "phase_start_path": "/run/telemetry/review-1-start.json"}
        with patch.object(agent_operation, "load_task", return_value=task), \
             patch.object(agent_operation.operation_journal, "inspect", return_value={"status": "absent"}), \
             patch.object(agent_operation.operation_journal, "read", return_value=({"repo": "api", "phase": "review", "slice_id": "slice-a"}, "hash")), \
             patch.object(agent_operation.operation_journal, "start_worker") as start:
            with self.assertRaisesRegex(FileNotFoundError, "missing or not executable") as failure:
                agent_operation.start(Path("/run/operations"), "review-1")
            self.assertEqual("slice-a", failure.exception.slice_id)
            start.assert_not_called()
        with patch.object(agent_operation, "load_task", return_value=task), \
             patch.object(agent_operation.operation_journal, "inspect", return_value={"status": "running"}), \
             patch.object(agent_operation.operation_journal, "start_worker", return_value=None) as start:
            self.assertIsNone(agent_operation.start(Path("/run/operations"), "review-1"))
            start.assert_called_once()

    def prepare_fixture(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        (root / ".codex/agents").mkdir(parents=True)
        role = root / ".codex/agents/reviewer.toml"
        role.write_text('name = "reviewer"\ndeveloper_instructions = "Review"\n')
        run = root / "run"
        run.mkdir()
        contract = run / "contract.json"
        contract.write_text(json.dumps({"schema_version": 2, "run_id": "run", "workflow": "ship", "repos": ["api"],
                                        "repo_paths": {"api": str(root)}}))
        operations = run / "operations"
        operations.mkdir()
        telemetry = run / "telemetry"
        telemetry.mkdir()
        (telemetry / "review-1-start.json").write_text(
            '{"schema_version":2,"event":"phase-start","phase":"review","phase_id":"review-1",'
            '"run_id":"run","workflow":"ship","repo":"api","at":"2026-01-01T00:00:00Z"}')
        return root, operations, contract, role

    def test_cross_repo_checker_locks_dependencies_only_for_the_new_policy(self):
        root, _, contract, _ = self.prepare_fixture()
        producer, consumer = root / "producer", root / "consumer"
        producer.mkdir()
        consumer.mkdir()
        value = {"repo_paths": {"producer": str(producer), "consumer": str(consumer)},
                 "repos": ["producer", "consumer"], "criteria": [{"id": "shared", "mandatory": True,
                 "repos": ["producer", "consumer"], "assessment_repo": "consumer"}],
                 "telemetry_policy": {"cross_repo_checker_binding_required": True}}
        contract.write_text(json.dumps(value))
        phase = {"phase": "checker", "repo": "consumer"}
        result = agent_operation.phase_locks(contract, value, phase, "plan-checker")
        expected = agent_operation.operation_journal.repository_locks.paths([str(producer), str(consumer)], write=False)
        self.assertEqual(expected, result)
        value["telemetry_policy"] = {}
        legacy = agent_operation.phase_locks(contract, value, phase, "plan-checker")
        self.assertEqual(agent_operation.operation_journal.repository_locks.paths([str(consumer)], write=False), legacy)

    def test_detached_agent_result_is_identified_and_reusable(self):
        root, operations, contract, _ = self.prepare_fixture()
        executable = root / "codex"
        executable.write_text(
            '#!' + sys.executable + '\n'
            'import json,sys\n'
            'prompt=sys.stdin.read()\n'
            'for event in [{"type":"thread.started","thread_id":"test-thread"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":prompt}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n')
        executable.chmod(0o755)
        agent_operation.prepare(operations, "review-1", "codex", str(executable), root, "reviewer",
                                "Review this", contract)
        worker = agent_operation.start(operations, "review-1")
        self.assertEqual(0, worker.wait(timeout=10))
        result = agent_operation.inspect(operations, "review-1")
        self.assertEqual("result", result["status"])
        self.assertEqual("test-thread", result["agent"]["session_id"])
        self.assertEqual("Review this", result["agent"]["result"])
        self.assertEqual(result, agent_operation.inspect(operations, "review-1"))
        contract.write_text('{"changed":true}')
        with self.assertRaisesRegex(ValueError, "input changed"):
            agent_operation.inspect(operations, "review-1")

    def test_prepared_task_is_idempotent_and_rejects_reuse(self):
        root, operations, contract, _ = self.prepare_fixture()
        args = (operations, "review-1", "codex", sys.executable, root, "reviewer")
        first = agent_operation.prepare(*args, "First prompt", contract)
        self.assertEqual(first, agent_operation.prepare(*args, "First prompt", contract))
        with self.assertRaisesRegex(ValueError, "different task"):
            agent_operation.prepare(*args, "Different prompt", contract)
        self.assertEqual("absent", agent_operation.inspect(operations, "review-1")["status"])

    def test_implementer_write_root_is_derived_from_the_phase_and_cannot_be_widened(self):
        root, operations, contract, _ = self.prepare_fixture()
        sibling = tempfile.TemporaryDirectory()
        self.addCleanup(sibling.cleanup)
        assigned = Path(sibling.name).resolve()
        data = json.loads(contract.read_text())
        data["repo_paths"]["api"] = str(assigned)
        contract.write_text(json.dumps(data))
        (root / ".codex/agents/implementer.toml").write_text(
            'name = "implementer"\ndeveloper_instructions = "Implement"\n')
        (contract.parent / "telemetry/implement-1-start.json").write_text(json.dumps({
            "schema_version": 2, "event": "phase-start", "phase": "implement", "phase_id": "implement-1",
            "run_id": "run", "workflow": "ship", "repo": "api", "at": "2026-01-01T00:00:00Z"}))
        path = agent_operation.prepare(operations, "implement-1", "codex", sys.executable, root, "implementer",
                                       "Implement assigned scope", contract)
        task = agent_operation.load_task(operations, "implement-1")
        self.assertEqual(str(assigned), task["argv"][task["argv"].index("--add-dir") + 1])
        task["argv"].insert(task["argv"].index("--add-dir"), "--add-dir")
        task["argv"].insert(task["argv"].index("--add-dir") + 1, str(root))
        Path(path).write_text(json.dumps(task))
        with self.assertRaisesRegex(ValueError, "command does not match"):
            agent_operation.load_task(operations, "implement-1")

    def test_resumed_repair_refuses_a_non_implementation_original_phase(self):
        root, operations, contract, _ = self.prepare_fixture()
        data = json.loads(contract.read_text())
        data["telemetry_policy"] = {"repair_phase_required": True, "agent_repair_required": True}
        contract.write_text(json.dumps(data))
        (root / ".codex/agents/implementer.toml").write_text(
            'name = "implementer"\ndeveloper_instructions = "Implement"\n')
        telemetry = contract.parent / "telemetry"
        original_phase = {"schema_version": 2, "event": "phase-start", "phase": "review-fix", "phase_id": "original",
                          "run_id": "run", "workflow": "ship", "repo": "api", "at": "2026-01-01T00:00:00Z"}
        (telemetry / "original-start.json").write_text(json.dumps(original_phase))
        agent_operation.prepare(operations, "original", "codex", sys.executable, root, "implementer",
                                "Original", contract)
        previous = contract.parent / "previous.json"
        previous.write_text(json.dumps({"implementation_phase_id": "original", "original_agent_id": "writer-id"}))
        current_phase = {**original_phase, "phase_id": "current", "previous_state_path": str(previous),
                         "previous_state_sha256": agent_operation.operation_journal.file_sha256(previous)}
        (telemetry / "current-start.json").write_text(json.dumps(current_phase))
        agent_operation.prepare(operations, "current", "codex", sys.executable, root, "implementer",
                                "Repair", contract, session_id="writer-id")
        with self.assertRaisesRegex(ValueError, "not an implementation phase"):
            agent_operation.load_task(operations, "current")

    def test_role_drift_prevents_dispatch(self):
        root, operations, contract, role = self.prepare_fixture()
        agent_operation.prepare(operations, "review-1", "codex", sys.executable, root, "reviewer",
                                "Review this", contract)
        role.write_text('name = "reviewer"\ndeveloper_instructions = "Changed"\n')
        with self.assertRaisesRegex(ValueError, "input changed"):
            agent_operation.start(operations, "review-1")

    def test_foreign_contract_is_refused(self):
        root, operations, _, _ = self.prepare_fixture()
        foreign = root / "contract.json"
        foreign.write_text('{}')
        with self.assertRaisesRegex(ValueError, "same run"):
            agent_operation.prepare(operations, "review-1", "codex", sys.executable, root, "reviewer",
                                    "Review this", foreign)

    def test_phase_start_binding_must_match_and_remain_unchanged(self):
        root, operations, contract, _ = self.prepare_fixture()
        phase = contract.parent / "telemetry/review-1-start.json"
        original = phase.read_text()
        phase.write_text(original.replace('"repo":"api"', '"repo":"other"'))
        with self.assertRaisesRegex(ValueError, "matching recorded phase"):
            agent_operation.prepare(operations, "review-1", "codex", sys.executable, root, "reviewer",
                                    "Review this", contract)
        phase.write_text(original)
        agent_operation.prepare(operations, "review-1", "codex", sys.executable, root, "reviewer",
                                "Review this", contract)
        phase.write_text(original + " ")
        with self.assertRaisesRegex(ValueError, "input changed"):
            agent_operation.start(operations, "review-1")

    def test_role_exclusion_is_checked_before_reading_role(self):
        root, operations, contract, role = self.prepare_fixture()
        data = json.loads(contract.read_text())
        data["read_excludes"] = {"api": [".codex/agents/reviewer.toml"]}
        contract.write_text(json.dumps(data))
        role.unlink()
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            agent_operation.prepare(operations, "review-1", "codex", sys.executable, root, "reviewer",
                                    "Review this", contract)

    def test_operation_file_exclusion_is_checked_before_inspection(self):
        root, operations, contract, _ = self.prepare_fixture()
        data = json.loads(contract.read_text())
        data["read_excludes"] = {"api": ["run/operations/review-1-task.json"]}
        contract.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            agent_operation.inspect(operations, "review-1")

    def test_consumer_implementer_locks_verified_producer_read_only(self):
        root, operations, contract, _ = self.prepare_fixture()
        consumer, producer = root / "consumer", root / "producer"
        consumer.mkdir()
        producer.mkdir()
        value = json.loads(contract.read_text())
        value.update(repos=["producer", "api"], repo_paths={"producer": str(producer), "api": str(consumer)},
                     telemetry_policy={"agent_handoff_binding_required": True},
                     repo_handoffs=[{"producer": "producer", "consumer": "api"}])
        contract.write_text(json.dumps(value))
        locks = agent_operation.phase_locks(contract, value, {"repo": "api"}, "implementer")
        expected = sorted([*agent_operation.operation_journal.repository_locks.paths([str(consumer)], write=True),
                           *agent_operation.operation_journal.repository_locks.paths([str(producer)], write=False)],
                          key=lambda item: item["path"])
        self.assertEqual(expected, locks)
        self.assertEqual([str(consumer)], agent_operation.writable_directories(contract, value, {"repo": "api"}, "implementer"))

    def test_worker_diagnostic_exclusion_is_checked_before_creation(self):
        root, operations, contract, _ = self.prepare_fixture()
        data = json.loads(contract.read_text())
        data["read_excludes"] = {"api": ["run/operations/review-1-worker-stderr"]}
        contract.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            agent_operation.operation_journal.start_worker(operations, "review-1", [sys.executable, "-c", "pass"],
                                                            root, policy_contract=str(contract))
        self.assertFalse((operations / "review-1-worker-stderr").exists())

    def test_journal_publish_checks_excluded_temporary_path_before_writing(self):
        root, operations, contract, _ = self.prepare_fixture()
        data = json.loads(contract.read_text())
        temporary = ".operation-" + ("a" * 32) + ".tmp"
        data["read_excludes"] = {"api": ["run/operations/" + temporary]}
        contract.write_text(json.dumps(data))
        with patch.object(agent_operation.operation_journal.secrets, "token_hex", return_value="a" * 32):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                agent_operation.operation_journal.publish(operations / "safe.json", {"x": 1},
                                                            policy_contract=str(contract))
        self.assertFalse((operations / temporary).exists())
        self.assertFalse((operations / "safe.json").exists())

    def test_guarded_listing_tolerates_only_disappearing_internal_temporary_files(self):
        root, operations, contract, _ = self.prepare_fixture()
        module_path = MODULE.with_name("guarded_artifacts.py")
        module_spec = importlib.util.spec_from_file_location("test_guarded_artifacts", module_path)
        module = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(module)
        access = module.GuardedArtifacts(agent_operation.runtime_access.state)
        actual_stat = os.stat
        for temporary in (".operation-" + "a" * 32 + ".tmp", ".setup-replacement-" + "b" * 32):
            with self.subTest(temporary=temporary):
                (operations / temporary).touch()
                def vanished(path, *args, **kwargs):
                    if path == temporary and kwargs.get("dir_fd") is not None:
                        raise FileNotFoundError(path)
                    return actual_stat(path, *args, **kwargs)
                with patch.object(module.os, "stat", side_effect=vanished):
                    self.assertNotIn(temporary, access.guarded_names(operations, None))
                (operations / temporary).unlink()
        for evidence in ("evidence.json", ".setup-replacement-not-a-valid-id"):
            with self.subTest(evidence=evidence):
                (operations / evidence).touch()
                def evidence_vanished(path, *args, **kwargs):
                    if path == evidence and kwargs.get("dir_fd") is not None:
                        raise FileNotFoundError(path)
                    return actual_stat(path, *args, **kwargs)
                with patch.object(module.os, "stat", side_effect=evidence_vanished):
                    with self.assertRaises(FileNotFoundError):
                        access.guarded_names(operations, None)
                (operations / evidence).unlink()

    def test_completed_agent_output_is_recovered_after_worker_crash(self):
        root, operations, contract, _ = self.prepare_fixture()
        executable = root / "codex"
        started, release = root / "started", root / "release"
        self.addCleanup(lambda: release.touch())
        executable.write_text(
            '#!' + sys.executable + '\n'
            'import json,pathlib,sys,time\n'
            'sys.stdin.read()\n'
            'for e in [{"type":"thread.started","thread_id":"actual-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":"done"}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(e),flush=True)\n'
            'pathlib.Path(' + repr(str(started)) + ').touch()\n'
            'p=pathlib.Path(' + repr(str(release)) + ')\n'
            'while not p.exists(): time.sleep(.02)\n')
        executable.chmod(0o755)
        agent_operation.prepare(operations, "review-1", "codex", str(executable), root, "reviewer",
                                "Review this", contract)
        worker = agent_operation.start(operations, "review-1")
        self.addCleanup(lambda: worker.poll() is None and worker.kill())
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(started.exists())
        worker.kill()
        worker.wait(timeout=5)
        release.touch()
        result = {"status": "uncertain"}
        deadline = time.monotonic() + 10
        while result["status"] != "recovered-result" and time.monotonic() < deadline:
            time.sleep(.02)
            result = agent_operation.inspect(operations, "review-1")
        self.assertEqual("recovered-result", result["status"], result)
        self.assertEqual("actual-id", result["agent"]["session_id"])
        self.assertIsNone(result["process"]["exit_code"])
        self.assertEqual("done", result["agent"]["result"])

    def test_interrupted_output_preserves_observed_session_without_claiming_result(self):
        root, operations, contract, _ = self.prepare_fixture()
        executable = root / "codex"
        started, release = root / "started", root / "release"
        self.addCleanup(lambda: release.touch())
        executable.write_text(
            '#!' + sys.executable + '\n'
            'import json,pathlib,sys,time\n'
            'sys.stdin.read()\n'
            'print(json.dumps({"type":"thread.started","thread_id":"actual-id"}),flush=True)\n'
            'pathlib.Path(' + repr(str(started)) + ').touch()\n'
            'p=pathlib.Path(' + repr(str(release)) + ')\n'
            'while not p.exists(): time.sleep(.02)\n')
        executable.chmod(0o755)
        agent_operation.prepare(operations, "review-1", "codex", str(executable), root, "reviewer",
                                "Review this", contract)
        worker = agent_operation.start(operations, "review-1")
        self.addCleanup(lambda: worker.poll() is None and worker.kill())
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(started.exists())
        worker.kill()
        worker.wait(timeout=5)
        release.touch()
        deadline = time.monotonic() + 10
        result = {"status": "running"}
        while result.get("process", {}).get("status") != "exited" and time.monotonic() < deadline:
            time.sleep(.02)
            result = agent_operation.inspect(operations, "review-1")
        self.assertEqual("incomplete-result", result["status"])
        self.assertEqual("exited", result["process"]["status"])
        self.assertEqual("actual-id", result["session_id"])
        self.assertIn("lacks an identified final result", result["error"])
        output = operations / "review-1-stdout"
        output.write_bytes(output.read_bytes() + b" ")
        changed = agent_operation.inspect(operations, "review-1")
        self.assertEqual("uncertain", changed["status"])
        self.assertIn("output changed", changed["recovery_error"])

    def test_role_change_while_waiting_for_repository_lock_prevents_launch(self):
        root, operations, contract, role = self.prepare_fixture()
        marker = root / "must-not-run"
        executable = root / "codex"
        executable.write_text('#!' + sys.executable + '\nimport pathlib\npathlib.Path(' + repr(str(marker)) + ').touch()\n')
        executable.chmod(0o755)
        agent_operation.prepare(operations, "review-1", "codex", str(executable), root, "reviewer",
                                "Review this", contract)
        task = agent_operation.load_task(operations, "review-1")
        lock_path = Path(task["locks"][0]["path"])
        agent_operation.operation_journal.repository_locks.directory(create=True)
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock_fd)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        worker = agent_operation.start(operations, "review-1")
        self.addCleanup(lambda: worker.poll() is None and worker.kill())
        deadline = time.monotonic() + 5
        while agent_operation.operation_journal.inspect(operations, "review-1")["status"] != "running" and time.monotonic() < deadline:
            time.sleep(.02)
        role.write_text('name = "reviewer"\ndeveloper_instructions = "Changed"\n')
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        self.assertEqual(0, worker.wait(timeout=10))
        record = agent_operation.inspect(operations, "review-1")
        self.assertEqual("process-failed", record["status"])
        self.assertIn("Agent preflight failed", record["process"]["error"])
        self.assertIsNone(record["process"]["exit_code"])
        self.assertFalse(marker.exists())

    def test_repair_source_change_while_waiting_prevents_launch(self):
        root, operations, contract, _ = self.prepare_fixture()
        source, marker = root / "source.txt", root / "must-not-run"
        source.write_text("original")
        executable = root / "codex"
        executable.write_text('#!' + sys.executable + '\nimport pathlib\npathlib.Path(' + repr(str(marker)) + ').touch()\n')
        executable.chmod(0o755)
        (root / ".codex/agents/implementer.toml").write_text(
            'name = "implementer"\ndeveloper_instructions = "Implement"\n')
        previous = contract.parent / "previous.json"
        previous.write_text(json.dumps({"scope": ["source.txt"], "source_scope": [], "excludes": []}))
        state = agent_operation.runtime_access.state
        manifest = state.capture(root, ["source.txt"])
        phase = {"schema_version": 2, "event": "phase-start", "phase": "review-fix", "phase_id": "review-1",
                 "run_id": "run", "workflow": "ship", "repo": "api", "at": "2026-01-01T00:00:00Z",
                 "previous_state_path": str(previous),
                 "previous_state_sha256": agent_operation.operation_journal.file_sha256(previous),
                 "repair_source": {"contract_sha256": agent_operation.operation_journal.file_sha256(contract),
                                   "manifest": manifest}}
        (contract.parent / "telemetry/review-1-start.json").write_text(json.dumps(phase))
        agent_operation.prepare(operations, "review-1", "codex", str(executable), root, "implementer",
                                "Fix this", contract)
        task = agent_operation.load_task(operations, "review-1")
        agent_operation.operation_journal.repository_locks.directory(create=True)
        lock_fd = os.open(task["locks"][0]["path"], os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock_fd)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        worker = agent_operation.start(operations, "review-1")
        self.addCleanup(lambda: worker.poll() is None and worker.kill())
        deadline = time.monotonic() + 5
        while agent_operation.operation_journal.inspect(operations, "review-1")["status"] != "running" and time.monotonic() < deadline:
            time.sleep(.02)
        source.write_text("changed by another run")
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        self.assertEqual(0, worker.wait(timeout=10))
        observation = agent_operation.inspect(operations, "review-1")
        self.assertEqual("process-failed", observation["status"])
        self.assertIn("Repair source changed", observation["process"]["error"])
        self.assertFalse(marker.exists())

    def test_consumer_repair_without_source_observation_is_rejected(self):
        root, operations, contract, _ = self.prepare_fixture()
        value = json.loads(contract.read_text())
        value["telemetry_policy"] = {"agent_handoff_binding_required": True}
        value["repo_handoffs"] = [{"producer": "other", "consumer": "api"}]
        contract.write_text(json.dumps(value))
        phase = {"phase": "review-fix", "repo": "api"}
        phase_path = contract.parent / "telemetry/review-1-start.json"
        phase_path.write_text(json.dumps(phase))
        sha = agent_operation.operation_journal.file_sha256
        task = {"phase_start_path": str(phase_path), "phase_start_sha256": sha(phase_path),
                "contract_path": str(contract), "contract_sha256": sha(contract), "role": "implementer"}
        with self.assertRaisesRegex(ValueError, "no source observation"):
            agent_operation.verify_repair_source(task)

    def test_consumer_repair_preflight_requires_original_handoff_marker(self):
        root, operations, contract, _ = self.prepare_fixture()
        value = json.loads(contract.read_text())
        value["telemetry_policy"] = {"agent_handoff_binding_required": True}
        value["repo_handoffs"] = [{"producer": "other", "consumer": "api"}]
        contract.write_text(json.dumps(value))
        (root / "source.txt").write_text("original")
        directory = contract.parent / "api"
        directory.mkdir()
        previous = directory / "state-1.json"
        previous.write_text(json.dumps({"scope": ["source.txt"], "source_scope": [], "excludes": []}))
        sha = agent_operation.operation_journal.file_sha256
        phase = {"phase": "review-fix", "repo": "api", "previous_state_path": str(previous),
                 "previous_state_sha256": sha(previous), "repair_source": {"contract_sha256": sha(contract),
                 "manifest": agent_operation.runtime_access.state.capture(root, ["source.txt"])}}
        phase_path = contract.parent / "telemetry/review-1-start.json"
        phase_path.write_text(json.dumps(phase))
        task = {"phase_start_path": str(phase_path), "phase_start_sha256": sha(phase_path),
                "contract_path": str(contract), "contract_sha256": sha(contract), "role": "implementer",
                "prompt": "repair without a handoff"}
        handoffs = SimpleNamespace(repair_reference=Mock(return_value={"path": "/handoff", "sha256": "a" * 64}),
                                   reference_marker=lambda reference: "bound-handoff")
        workflow = SimpleNamespace(contract=lambda _: value,
            history=lambda *_: [(1, previous, json.loads(previous.read_text()))],
            guarded_sha=lambda path, _: sha(path), repo_handoffs=handoffs)
        fake_spec = SimpleNamespace(loader=SimpleNamespace(exec_module=lambda _: None))
        with patch.object(agent_operation.importlib.util, "spec_from_file_location", return_value=fake_spec), \
             patch.object(agent_operation.importlib.util, "module_from_spec", return_value=workflow):
            with self.assertRaisesRegex(ValueError, "does not bind"):
                agent_operation.verify_repair_source(task)
            task["prompt"] += "\nbound-handoff\n"
            agent_operation.verify_repair_source(task)
        self.assertEqual(2, handoffs.repair_reference.call_count)

    def test_non_git_slice_recheck_detects_new_file_in_write_scope(self):
        root, operations, contract, _ = self.prepare_fixture()
        source = root / "src"
        source.mkdir()
        (source / "first.py").write_text("original")
        previous = contract.parent / "previous.json"
        previous.write_text(json.dumps({"touched": ["src/first.py"], "excludes": [], "slice_id": "slice-a"}))
        state = agent_operation.runtime_access.state
        phase = {"schema_version": 2, "event": "phase-start", "phase": "review-fix", "phase_id": "review-1",
                 "run_id": "run", "workflow": "ship", "repo": "api", "slice_id": "slice-a",
                 "at": "2026-01-01T00:00:00Z", "previous_state_path": str(previous),
                 "previous_state_sha256": agent_operation.operation_journal.file_sha256(previous),
                 "repair_source": {"contract_sha256": agent_operation.operation_journal.file_sha256(contract),
                                   "scope_coverage": ["src/*.py"], "manifest": state.capture(root, ["src/first.py"])}}
        phase_path = contract.parent / "telemetry/review-1-start.json"
        phase_path.write_text(json.dumps(phase))
        task = {"phase_start_path": str(phase_path),
                "phase_start_sha256": agent_operation.operation_journal.file_sha256(phase_path),
                "contract_path": str(contract), "contract_sha256": agent_operation.operation_journal.file_sha256(contract)}
        agent_operation.verify_repair_source(task)
        (source / "second.py").write_text("new content")
        with self.assertRaisesRegex(ValueError, "Repair source changed"):
            agent_operation.verify_repair_source(task)




if __name__ == "__main__":
    unittest.main()
