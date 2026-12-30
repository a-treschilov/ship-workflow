"""An interrupted direct check needs a bound, confirmed guardian exit."""

import importlib.util
from contextlib import nullcontext
import hashlib
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from lifecycle_context import workflow as actual_workflow


spec = importlib.util.spec_from_file_location("ship_test_direct_check_boundary",
    Path(__file__).resolve().parents[2] / "lib" / "direct_check_boundary.py")
boundary = importlib.util.module_from_spec(spec)
spec.loader.exec_module(boundary)


class DirectCheckBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.contract = Path("/run/contract.json")
        self.identifier = "auto-gates-abcdef"
        self.output = "/run/gates/repo/" + self.identifier
        self.ops = self.contract.parent / "operations"
        self.task = self.ops / (self.identifier + "-gate-task.json")
        self.intent = self.ops / (self.identifier + "-intent.json")
        self.process = self.ops / (self.identifier + "-process.json")
        self.end = self.ops / (self.identifier + "-process-end.json")
        argv = ["python3", "--contract", str(self.contract), "--repo", "repo", "--out-dir", self.output]
        task = {"id": self.identifier, "contract_path": str(self.contract), "argv": argv, "cwd": "/project", "locks": []}
        intent = {"argv": argv, "cwd": "/project", "locks": [], "policy_contract": str(self.contract)}
        process = {"schema_version": 1, "id": self.identifier, "group": 123, "intent_sha256": "intent-hash"}
        end = {"schema_version": 1, "id": self.identifier, "group": 123, "start_sha256": "process-hash"}
        self.files = {str(self.task): task, str(self.intent): intent, str(self.process): process, str(self.end): end}
        self.workflow = SimpleNamespace(state=actual_workflow.state, guard_path=Mock(), read_policy=lambda value: (), guarded_exists=lambda path, value: str(path) in self.files,
            guarded_load=lambda path, value: self.files[str(path)],
            guarded_sha=lambda path, value: "process-hash" if Path(path) == self.process else "intent-hash")
        self.journal = SimpleNamespace(inspect=Mock(return_value={"status": "uncertain", "process": {"status": "exited"}}))

    def test_direct_check_requires_explicit_completion_before_publishing_end(self):
        value = {"repos": ["repo"], "run_id": "run-1"}
        journal = SimpleNamespace(publish=Mock())
        workflow = SimpleNamespace(contract=lambda *_: value, require=actual_workflow.require,
            guarded_resolve=lambda path, value: Path(path), guarded_sha=lambda *_: "start-sha", guard_path=lambda *_: None,
            _load_internal=lambda _: journal, prepare_run_artifact=lambda *_: nullcontext(),
            failed_check_boundary=lambda *_: nullcontext(), pending_slice_failed_check=lambda *_: None,
            state=SimpleNamespace(open_directory=lambda *_args, **_kwargs: nullcontext()))
        origin = {"kind": "author", "operation_id": "author", "process_sha256": "sha"}
        with patch.object(boundary, "author_origin", return_value=origin):
            with boundary.track(self.contract, "repo", "/evidence", "task-run", workflow=workflow) as operation:
                self.assertTrue(operation.bound)
                self.assertTrue(operation.unconfirmed)
            self.assertEqual(1, journal.publish.call_count)
            with self.assertRaises(RuntimeError):
                with boundary.track(self.contract, "repo", "/evidence", "task-run", workflow=workflow):
                    raise RuntimeError("failed before completion")
            self.assertEqual(2, journal.publish.call_count)
            with boundary.track(self.contract, "repo", "/evidence", "task-run", workflow=workflow) as operation:
                operation.unconfirmed = False
            self.assertEqual(4, journal.publish.call_count)

    def test_only_bound_guardian_exit_settles_interrupted_check(self):
        end = self.files.pop(str(self.end))
        with patch.object(boundary.os, "getpgrp", return_value=123):
            origin = boundary.origin(self.contract, {}, "repo", self.output, workflow=self.workflow)
        self.assertIsNotNone(origin)
        self.files[str(self.end)] = end
        start = {"origin": origin, "out_dir": self.output}
        self.assertTrue(boundary.confirmed_exit(self.contract, {}, "repo", start, workflow=self.workflow, journal=self.journal))
        self.journal.inspect.return_value = {"status": "uncertain", "process": {"status": "unconfirmed"}}
        self.assertFalse(boundary.confirmed_exit(self.contract, {}, "repo", start, workflow=self.workflow, journal=self.journal))
        self.journal.inspect.return_value = {"status": "finished"}
        self.files[str(self.end)]["group"] = 999
        self.assertFalse(boundary.confirmed_exit(self.contract, {}, "repo", start, workflow=self.workflow, journal=self.journal))

    def test_unbound_process_is_never_assumed_settled(self):
        with patch.object(boundary.os, "getpgrp", return_value=123):
            self.assertIsNone(boundary.origin(self.contract, {}, "repo", self.output, workflow=self.workflow))
        self.files.pop(str(self.end))
        with patch.object(boundary.os, "getpgrp", return_value=999):
            self.assertIsNone(boundary.origin(self.contract, {}, "repo", self.output, workflow=self.workflow))
        self.assertFalse(boundary.confirmed_exit(self.contract, {}, "repo", {"out_dir": self.output},
                                                 workflow=self.workflow, journal=self.journal))

    def test_guarded_output_is_checked_before_journal_inspection(self):
        end = self.files.pop(str(self.end))
        with patch.object(boundary.os, "getpgrp", return_value=123):
            origin = boundary.origin(self.contract, {}, "repo", self.output, workflow=self.workflow)
        self.files[str(self.end)] = end
        def guard(path, value):
            if str(path).endswith("-stdout"):
                raise ValueError("excluded output")
        self.workflow.guard_path.side_effect = guard
        self.journal.inspect.side_effect = lambda *args, guard: guard(self.identifier + "-stdout")
        with self.assertRaisesRegex(ValueError, "excluded output"):
            boundary.confirmed_exit(self.contract, {}, "repo", {"origin": origin, "out_dir": self.output},
                                    workflow=self.workflow, journal=self.journal)
        self.journal.inspect.assert_called_once()

    def test_reserved_slice_check_requires_original_operation_and_checkpoint(self):
        identifier = "auto-slice-pre-review-" + "a" * 64
        task_path = self.ops / (identifier + "-gate-task.json")
        state_path = self.contract.parent / "repo/slices/a/state.json"
        checkpoint_path = self.contract.parent / "repo/checkpoint.json"
        reserved = {"authorization": {"execution_order": ["a"]}, "path": "/run/reservation.json", "sha256": "reserved",
                    "reference": {"path": "/run/authorization.json", "sha256": "authorized"}}
        task = {"repo": "repo", "slice_id": "a", "state_path": str(state_path), "state_sha256": "state",
                "argv": ["--slice", "a", "--group", "pre_review_checks"]}
        self.files[str(task_path)] = task
        self.workflow.history = lambda *args: [(1, state_path, {"integration_path": str(checkpoint_path)})]
        self.workflow.guarded_sha = lambda path, value: "state" if Path(path) == state_path else "checkpoint"
        proof = {"reservation_path": reserved["path"], "reservation_sha256": reserved["sha256"],
                 "authorization_path": reserved["reference"]["path"],
                 "authorization_sha256": reserved["reference"]["sha256"]}
        self.workflow._load_internal = lambda name: SimpleNamespace(
            verify_historical=lambda *args, **kwargs: proof)
        bound = {"operation_id": identifier}
        check = lambda group, slice_id, origin: boundary.reserved_slice_check(
            self.contract, {}, "repo", group, slice_id, origin, reserved, workflow=self.workflow)
        self.assertTrue(check("pre_review_checks", "a", bound))
        self.assertFalse(check("pre_review_checks", "b", bound))
        self.assertFalse(check("pre_review_checks", "a", None))
        self.assertFalse(check("gate_checks", "a", bound))
        proof["reservation_sha256"] = "different"
        self.assertFalse(check("pre_review_checks", "a", bound))

    def test_reserved_operation_cannot_start_the_same_check_twice(self):
        path = self.ops / "direct-check-1-start.json"
        self.files[str(path)] = {"origin": {"operation_id": "different"}}
        self.workflow.guarded_exists = lambda path, value: True
        self.workflow.guarded_names = lambda path, value: ["direct-check-1-start.json"]
        self.workflow.require = lambda condition, message: None if condition else (_ for _ in ()).throw(ValueError(message))
        binding = {"operation_id": "selected"}
        boundary.require_unique_reserved_check(self.ops, {}, binding, workflow=self.workflow)
        self.files[str(path)]["origin"]["operation_id"] = "selected"
        with self.assertRaisesRegex(ValueError, "already started"):
            boundary.require_unique_reserved_check(self.ops, {}, binding, workflow=self.workflow)

    def test_reserved_checks_cannot_overlap_an_uncertain_repository_check(self):
        identifier = "direct-check-1"
        start_path, end_path = self.ops / (identifier + "-start.json"), self.ops / (identifier + "-end.json")
        value = {"run_id": "run-1"}
        self.files[str(start_path)] = {"schema_version": 1, "run_id": "run-1", "id": identifier, "repo": "repo",
                                       "origin": {"operation_id": "other-operation"}}
        self.workflow.guarded_exists = lambda path, value: Path(path) == self.ops or str(path) in self.files
        self.workflow.guarded_names = lambda path, value: [start_path.name]
        self.workflow.guarded_sha = lambda path, value: "start-sha"
        self.workflow.require = lambda condition, message: None if condition else (_ for _ in ()).throw(ValueError(message))
        with patch.object(boundary, "confirmed_exit", return_value=False):
            with self.assertRaisesRegex(ValueError, "requires reconciliation"):
                boundary.require_settled_reserved_checks(self.contract, self.ops, value, "repo",
                                                         workflow=self.workflow, journal=self.journal)
        with patch.object(boundary, "confirmed_exit", return_value=True):
            boundary.require_settled_reserved_checks(self.contract, self.ops, value, "repo",
                                                     workflow=self.workflow, journal=self.journal)
        self.files[str(end_path)] = {"schema_version": 1, "id": identifier, "start_sha256": "start-sha", "status": "returned"}
        prior = {"kind": "author", "operation_id": "other-operation", "process_sha256": "process-sha"}
        self.files[str(start_path)]["origin"] = prior
        self.files[str(start_path)]["command_sha256"] = "a" * 64
        with patch.object(boundary, "confirmed_exit", return_value=False):
            boundary.require_settled_reserved_checks(self.contract, self.ops, value, "repo", workflow=self.workflow,
                journal=self.journal, current_binding=prior, current_command_sha256="b" * 64)
            with self.assertRaisesRegex(ValueError, "requires reconciliation"):
                boundary.require_settled_reserved_checks(self.contract, self.ops, value, "repo", workflow=self.workflow,
                    journal=self.journal, current_binding=prior, current_command_sha256="a" * 64)
            with self.assertRaisesRegex(ValueError, "requires reconciliation"):
                boundary.require_settled_reserved_checks(self.contract, self.ops, value, "repo", workflow=self.workflow,
                    journal=self.journal, current_binding={"kind": "author", "operation_id": "different"},
                    current_command_sha256="b" * 64)
            self.files[str(start_path)].pop("origin")
            with self.assertRaisesRegex(ValueError, "requires reconciliation"):
                boundary.require_settled_reserved_checks(self.contract, self.ops, value, "repo", workflow=self.workflow,
                    journal=self.journal, current_binding=prior, current_command_sha256="b" * 64)
            self.files[str(start_path)]["origin"] = prior
        self.files[str(end_path)]["start_sha256"] = "different"
        with self.assertRaisesRegex(ValueError, "no valid completion"):
            boundary.require_settled_reserved_checks(self.contract, self.ops, value, "repo",
                                                     workflow=self.workflow, journal=self.journal)

    def test_reserved_check_requires_real_bound_guardian_exit(self):
        identifier = "direct-check-1"
        start_path, end_path = self.ops / (identifier + "-start.json"), self.ops / (identifier + "-end.json")
        start = {"schema_version": 1, "run_id": "run-1", "id": identifier, "repo": "repo", "out_dir": self.output,
                 "origin": {"operation_id": self.identifier, "process_path": str(self.process),
                            "process_sha256": "process-hash"}}
        self.files[str(start_path)] = start
        self.workflow.guarded_exists = lambda path, value: Path(path) == self.ops or str(path) in self.files
        self.workflow.guarded_names = lambda path, value: [start_path.name]
        self.workflow.guarded_sha = lambda path, value: ("process-hash" if Path(path) == self.process else
                                                        "start-hash" if Path(path) == start_path else "intent-hash")
        self.workflow.require = lambda condition, message: None if condition else (_ for _ in ()).throw(ValueError(message))
        def verify():
            boundary.require_settled_reserved_checks(self.contract, self.ops, {"run_id": "run-1"}, "repo",
                                                     workflow=self.workflow, journal=self.journal)
        verify()
        for observed in ({"status": "running"}, {"status": "uncertain", "process": {"status": "unconfirmed"}}):
            self.journal.inspect.return_value = observed
            with self.subTest(observed=observed), self.assertRaisesRegex(ValueError, "requires reconciliation"):
                verify()
        self.journal.inspect.return_value = {"status": "finished"}
        self.files[str(self.end)]["group"] = 999
        with self.assertRaisesRegex(ValueError, "requires reconciliation"):
            verify()
        self.files[str(self.end)]["group"] = 123
        self.files[str(self.end)]["schema_version"] = 2
        with self.assertRaisesRegex(ValueError, "requires reconciliation"):
            verify()
        self.files[str(self.end)]["schema_version"] = 1
        self.files[str(end_path)] = {"schema_version": 1, "id": identifier, "start_sha256": "wrong", "status": "returned"}
        with self.assertRaisesRegex(ValueError, "no valid completion"):
            verify()

    def test_reserved_author_check_requires_its_original_task_and_operation(self):
        identifier = "auto-slice-failed-check-" + "a" * 64
        task_path = self.contract.parent / "tasks" / (identifier + ".json")
        self.files[str(task_path)] = {"evidence_dir": "/run/evidence", "slice_failed_check": True}
        reserved = {"authorization": {"write_scopes": {"a": ["a.txt"]}, "execution_order": ["a"]},
                    "path": "/run/reservation", "sha256": "sha"}
        checkpoint = {"repo": "repo", "slice_id": "a", "reservation_path": reserved["path"],
                      "reservation_sha256": reserved["sha256"]}
        self.workflow._load_internal = lambda name: SimpleNamespace(
            validate_active=lambda *args, **kwargs: {"checkpoint": checkpoint})
        binding = {"kind": "author", "operation_id": identifier}
        check = lambda task, out, author: boundary.reserved_author_check(
            self.contract, {}, "repo", out, "a", identifier, task, author, reserved, workflow=self.workflow)
        self.assertTrue(check(str(task_path), "/run/evidence", binding))
        self.assertFalse(check("/run/other-task.json", "/run/evidence", binding))
        self.assertFalse(check(str(task_path), "/run/other-evidence", binding))
        self.assertFalse(check(str(task_path), "/run/evidence", {"kind": "author", "operation_id": "other"}))

    def test_reserved_author_check_rejects_unassigned_slice(self):
        reserved = {"authorization": {"execution_order": []}}
        self.assertFalse(boundary.reserved_author_check(self.contract, {}, "repo", "/evidence", "a", "phase", "/task",
                            {"kind": "author", "operation_id": "phase"}, reserved, workflow=self.workflow))

    def test_reserved_slice_check_rejects_unbound_operation(self):
        self.assertFalse(boundary.reserved_slice_check(self.contract, {}, "repo", "pre_review_checks", "a", None, {},
                                                       workflow=self.workflow))

    def test_reserved_review_author_requires_current_finding_and_original_task(self):
        identifier = "auto-slice-repair-123"
        task_path = self.contract.parent / "tasks" / (identifier + ".json")
        state_path = self.contract.parent / "repo/slices/a/state-5.json"
        original_path = self.contract.parent / "tasks/original.json"
        directory = self.contract.parent / "repo/slices/a/repair" / identifier
        original = {"repo": "repo", "slice_id": "a"}
        expected = {**original, "slice_author_phase_id": identifier, "evidence_dir": str(directory / "evidence"),
                    "findings": "/run/review.json", "round_dir": str(directory / "round")}
        reserved = {"authorization": {"execution_order": ["a"]}, "path": "/run/reservation", "sha256": "sha"}
        start = {"phase": "review-fix", "action": "review-fix", "repo": "repo", "slice_id": "a", "at": "time",
                 "agent_id": "author", "previous_state_path": str(state_path),
                 "slice_repair_source": {"integration_context": {"reservation": {"path": reserved["path"], "sha256": "sha"}}}}
        self.files.update({str(task_path): expected, str(original_path): original,
                           str(self.contract.parent / "telemetry" / (identifier + "-start.json")): start})
        self.workflow.history = lambda *args: [(1, Path("/initial"), {"implementation_task_path": str(original_path)}),
                                                (5, state_path, {"status": "needs-fix", "author_agent_id": "author",
                                                                 "review_path": "/run/review.json"})]
        self.workflow._load_internal = lambda name: SimpleNamespace(verify_historical=Mock())
        self.assertTrue(boundary.reserved_review_task(self.contract, {}, "repo", "a", identifier, task_path, reserved,
                                                      workflow=self.workflow))
        start["agent_id"] = "other"
        self.assertFalse(boundary.reserved_review_task(self.contract, {}, "repo", "a", identifier, task_path, reserved,
                                                       workflow=self.workflow))
        retry_id = identifier + "-retry-1"
        retry_path = self.contract.parent / "tasks" / (retry_id + ".json")
        retry_dir = self.contract.parent / "repo/slices/a/repair" / retry_id
        retry_start = {**start, "agent_id": "author", "repair_recovery_path": "/run/recovery.json"}
        self.files[str(self.contract.parent / "telemetry" / (retry_id + "-start.json"))] = retry_start
        self.files[str(retry_path)] = {**original, "slice_author_phase_id": retry_id,
            "evidence_dir": str(retry_dir / "evidence"), "findings": "/run/review.json", "round_dir": str(retry_dir / "round")}
        partial = {"files": {"a.txt": "partial"}}
        verifier = Mock()
        retry = SimpleNamespace(base_identifier=lambda *_args, **_kwargs: identifier,
                                validate_chain=Mock(return_value=(None, None, partial, "/run/recovery.json")))
        self.workflow._load_internal = lambda name: {"slice_author_binding":
            SimpleNamespace(verify_historical=verifier), "slice_repair_retry": retry}[name]
        self.assertTrue(boundary.reserved_review_task(self.contract, {}, "repo", "a", retry_id, retry_path, reserved,
                                                       workflow=self.workflow))
        self.assertEqual(partial, verifier.call_args.kwargs["partial_source"])

    def test_reserved_review_task_rejects_unassigned_slice(self):
        reserved = {"authorization": {"execution_order": []}}
        self.assertFalse(boundary.reserved_review_task(self.contract, {}, "repo", "a", "phase", Path("/task"), reserved,
                                                        workflow=self.workflow))

    def test_reserved_gate_task_binds_current_reservation_and_original_author(self):
        identifier = "auto-slice-gate-fix-intent-hash"
        slice_state = self.contract.parent / "repo/slices/a/state-2.json"
        repo_state = self.contract.parent / "repo/state-4.json"
        task_path = self.contract.parent / "tasks" / (identifier + ".json")
        original_path = self.contract.parent / "tasks/original.json"
        original = {"baseline_dir": "/baseline", "write_scope": ["a.txt"]}
        gate = {"slice_id": "a", "slice_state_path": str(slice_state), "slice_state_sha256": "intent-hash",
                "path": "/run/failure.json", "sha256": "failure-sha"}
        reference = {"path": "/run/auth.json", "sha256": "auth-sha"}
        observation = {"gate_failure": {"path": gate["path"], "sha256": gate["sha256"]}}
        start = {"phase": "gate-fix", "phase_id": identifier, "action": "gate-fix", "repo": "repo", "slice_id": "a", "agent_id": "author",
                 "previous_state_path": str(slice_state), "previous_state_sha256": "intent-hash",
                 "gate_reservation_state_path": str(repo_state), "gate_reservation_state_sha256": "intent-hash",
                 "slice_repair_source": observation, "at": "now"}
        self.files[str(self.contract.parent / "telemetry" / (identifier + "-start.json"))] = start
        self.files[str(original_path)] = original
        evidence = self.contract.parent / "repo/slices/a/gate-repair" / identifier / "evidence"
        self.files[str(task_path)] = {**original, "slice_author_phase_id": identifier, "evidence_dir": str(evidence)}
        repo_event = {"slice_gate_reservation": gate, "slice_failed_check_reservation": reference}
        slice_event = {"author_agent_id": "author", "implementation_task_path": str(original_path)}
        self.workflow.history = lambda path, _: ([(2, slice_state, slice_event)] if str(path).endswith("/slices/a") else
                                                  [(4, repo_state, repo_event)])
        self.workflow.validate_history = Mock()
        self.workflow._load_internal = lambda name: SimpleNamespace(verify_historical=Mock())
        reserved = {"authorization": {"execution_order": ["a"]}, "reference": reference}
        check = lambda: boundary.reserved_gate_task(self.contract, {}, "repo", "a", identifier, task_path, reserved,
                                                    workflow=self.workflow)
        self.assertTrue(check())
        start["agent_id"] = "other"
        self.assertFalse(check())
        start["agent_id"] = None
        slice_event["author_agent_id"] = None
        self.assertFalse(check())
        slice_event["author_agent_id"] = "author"
        start["agent_id"] = "author"
        self.files[str(task_path)]["baseline_dir"] = "/foreign"
        self.assertFalse(check())
        self.files[str(task_path)]["baseline_dir"] = "/baseline"
        repo_event["slice_failed_check_reservation"] = {"path": "/other", "sha256": "auth-sha"}
        self.assertFalse(check())
        repo_event["slice_failed_check_reservation"] = reference
        retry_id = identifier + "-retry-1"
        retry_task = self.contract.parent / "tasks" / (retry_id + ".json")
        retry_start = {**start, "phase_id": retry_id, "repair_recovery_path": "/run/recovery.json"}
        self.files[str(self.contract.parent / "telemetry" / (retry_id + "-start.json"))] = retry_start
        self.files[str(retry_task)] = {**original, "slice_author_phase_id": retry_id,
            "evidence_dir": str(self.contract.parent / "repo/slices/a/gate-repair" / retry_id / "evidence")}
        partial = {"files": {"a.txt": "partial"}}
        verifier = Mock()
        chain = Mock(return_value=(None, None, partial, "/run/recovery.json", ["a.txt"], None, None))
        self.workflow._load_internal = lambda name: {"slice_author_binding":
            SimpleNamespace(verify_historical=verifier), "slice_gate_retry": SimpleNamespace(validate_chain=chain)}[name]
        self.assertTrue(boundary.reserved_gate_task(self.contract, {}, "repo", "a", retry_id, retry_task, reserved,
                                                    workflow=self.workflow))
        self.assertEqual(partial, verifier.call_args.kwargs["partial_source"])
        self.assertEqual(["a.txt"], verifier.call_args.kwargs["allowed_touched"])

    def test_author_guardian_settles_only_its_bound_task_and_process(self):
        identifier = "auto-author-abc"
        task_path = self.ops / (identifier + "-task.json")
        intent_path = self.ops / (identifier + "-intent.json")
        process_path = self.ops / (identifier + "-process.json")
        end_path = self.ops / (identifier + "-process-end.json")
        phase_path = self.contract.parent / "telemetry" / (identifier + "-start.json")
        task = {"role": "implementer", "contract_path": str(self.contract), "phase_start_path": str(phase_path),
                "argv": ["agent"], "cwd": "/project", "locks": ["repo"], "prompt": "do work"}
        self.files.update({str(task_path): task, str(phase_path): {"repo": "repo"},
            str(intent_path): {"id": identifier, "policy_contract": str(self.contract), "argv": task["argv"],
                "cwd": task["cwd"], "locks": task["locks"],
                "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest()},
            str(process_path): {"schema_version": 1, "id": identifier, "group": 123, "intent_sha256": "intent-hash"}})
        self.workflow.guarded_names = lambda directory, value: [process_path.name]
        self.workflow._load_internal = lambda name: SimpleNamespace(load_task=lambda *args, **kwargs: task)
        self.workflow.require = lambda condition, message: None if condition else (_ for _ in ()).throw(ValueError(message))
        self.workflow.guarded_sha = lambda path, value: ("process-hash" if Path(path) == process_path else
                                                        "task-hash" if Path(path) == task_path else "intent-hash")
        with patch.object(boundary.os, "getpgrp", return_value=123):
            origin = boundary.author_origin(self.contract, {}, "repo", workflow=self.workflow)
        self.assertEqual("author", origin["kind"])
        self.assertFalse(boundary.confirmed_exit(self.contract, {}, "repo", {"origin": origin},
                                                  workflow=self.workflow, journal=self.journal))
        self.files[str(end_path)] = {"schema_version": 1, "id": identifier, "group": 123, "start_sha256": "process-hash"}
        self.assertTrue(boundary.confirmed_exit(self.contract, {}, "repo", {"origin": origin},
                                                 workflow=self.workflow, journal=self.journal))
        self.files[str(intent_path)]["stdin_sha256"] = "different"
        self.assertFalse(boundary.confirmed_exit(self.contract, {}, "repo", {"origin": origin},
                                                  workflow=self.workflow, journal=self.journal))


if __name__ == "__main__":
    unittest.main()
