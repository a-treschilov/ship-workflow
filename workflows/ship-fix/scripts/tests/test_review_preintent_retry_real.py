"""A reviewer worker can recover a confirmed pre-intent failure."""

import hashlib
import fcntl
import importlib.util
import json
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_agent_review import AgentReviewTests, autonomous_review, workflow


class ReviewPreintentRetryTests(AgentReviewTests):
    def test_recovered_review_phase_locks_repository_before_boundary(self):
        order = []
        deadline = datetime(2099, 1, 1, tzinfo=timezone.utc)
        read_fd, write_fd = os.pipe()
        os.close(write_fd)
        @contextmanager
        def boundary(contract, *, deadline=None):
            self.assertLessEqual(deadline, expected_deadline)
            order.append("boundary")
            yield
        expected_deadline = deadline
        def acquire(locks, *, deadline):
            self.assertLessEqual(datetime.fromisoformat(deadline), expected_deadline)
            order.append("repository")
            return [read_fd]
        journal = SimpleNamespace(autonomous_deadline=lambda _: deadline, acquire_repository_locks=acquire)
        handoffs = SimpleNamespace(consumer_locks=lambda *args, **kwargs: [{"path": "/tmp/test-lock", "mode": "exclusive"}])
        access = SimpleNamespace(contract=lambda _: {"repos": ["api"], "autonomy": {"technical_retries": 0}},
                                 guarded_sha=lambda *_: "unchanged")
        artifacts = SimpleNamespace(guard_path=lambda *_: None, read_policy=lambda _: ())
        recorder = workflow.phase_events.PhaseRecorder(workflow.state, artifacts, None, 1, {}, access, journal, handoffs, boundary)
        record = {"event": "phase-start", "phase": "review", "repo": "api", "previous_state_sha256": "a" * 64,
                  "phase_id": "auto-review-" + "a" * 64 + "-retry-1", "review_source_policy": "bound"}
        with self.assertRaisesRegex(ValueError, "requires a bound source"):
            recorder.phase_from_record("/tmp/run/contract.json", {**record, "review_source_policy": None}, "/tmp/out")
        with patch.object(recorder, "_phase_from_record", side_effect=lambda *args, **kwargs: order.append("phase")):
            recorder.phase_from_record("/tmp/run/contract.json", record, "/tmp/out")
        self.assertEqual(["repository", "boundary", "phase"], order)

    def test_retry_classifier_is_guarded_before_import(self):
        with patch.object(autonomous_review.phase.agent_operation.runtime_access, "guard",
                          side_effect=ValueError("read_excludes")), patch.object(autonomous_review, "load") as load:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                autonomous_review.technical_failure({"status": "process-failed"}, {"status": "failed"},
                                                    contract=self.contract)
        load.assert_not_called()

    def test_corrected_reviewer_host_continues_same_run_and_seals_recovery(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 0, "recovery_retries": 1, "deadline_seconds": 86400}
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True}
        self.save("contract.json", self.c)
        self.save("run.json", {"schema_version": 2, "run_id": self.c["run_id"], "workflow": self.c["workflow"],
                               "repos": self.c["repos"], "description": "Reviewer recovery fixture",
                               "started_at": datetime.now(timezone.utc).isoformat()})
        self.ready()
        self.implement()
        (self.run / "operations").mkdir(exist_ok=True)
        original_deadline = autonomous_review.load("autonomous_schedule").binding(
            Path(self.contract), self.c, datetime.now(timezone.utc))
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        with patch.object(autonomous_review.phase.agent_operation, "start", return_value=None):
            first = autonomous_review.advance(*args)
        identifier = first["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("review worker failed before intent")
        deadline = time.monotonic() + 120
        result = first
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            time.sleep(.02)
        self.assertEqual("blocked", result["status"], result)
        self.executable.chmod(0o644)
        self.addCleanup(self.executable.chmod, 0o755)
        result = {"status": "running"}
        while time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            if (result["status"] not in {"running", "uncertain"} and
                    not (result.get("diagnostic", {}).get("status") == "unverified"
                         and "waiting for repository lock" in result["diagnostic"].get("reason", ""))):
                break
            time.sleep(.02)
        self.assertEqual("unavailable", result.get("dependency_observation", {}).get("status"), result)
        runtime = autonomous_review.phase.agent_operation.runtime_access
        original_guard = runtime.guard
        def guarded_probe(contract, paths):
            if any(Path(path).name == "recovery_probe.py" for path in paths):
                raise ValueError("read_excludes")
            return original_guard(contract, paths)
        with patch.object(runtime, "guard", side_effect=guarded_probe), patch.object(
                autonomous_review, "load", wraps=autonomous_review.load) as loaded:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                autonomous_review.advance(*args)
            self.assertNotIn("recovery_probe", [call.args[0] for call in loaded.call_args_list])
        blocker = result["blocker"]
        diagnosis = autonomous_review.load("status_diagnosis")
        status = diagnosis.attach_budget({**result, "repo": "api", "stage": "review"}, self.contract, workflow,
                                         autonomous_review.journal, autonomous_review.phase.agent_operation.runtime_access)
        self.assertEqual("recover", status["diagnosis"]["next_action"], status)
        self.assertEqual("scheduler-binding", status["diagnosis"]["deadline_source"])
        self.assertEqual(original_deadline.isoformat(), status["diagnosis"]["original_deadline_at"])
        self.assertEqual({"used": 0, "limit": 1, "remaining": 1}, status["diagnosis"]["budgets"]["recovery_retries"])
        self.executable.chmod(0o755)
        ledger = autonomous_review.load("recovery_ledger")
        recovered = {"status": "running"}
        while recovered["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            recovered = ledger.recover(self.contract, blocker, "Restored reviewer host executable")
            time.sleep(.02)
        self.assertEqual("recorded", recovered["status"], recovered)
        value = workflow.contract(self.contract)
        module = Path(autonomous_review.__file__).with_name("reviewer_recovery_probe.py")
        inherited = workflow.with_read_policy(value, ((str(module.parent), (module.name,)),))
        with patch("importlib.util.spec_from_file_location", wraps=importlib.util.spec_from_file_location) as loaded:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                autonomous_review.load("author_recovery_proof").successful(
                    self.contract, inherited, "api", identifier.removeprefix("auto-review-"), identifier, live=False, guard_path=workflow.guard_path)
            self.assertNotIn(str(module), [str(call.args[1]) for call in loaded.call_args_list if len(call.args) > 1])
        role = operations / (identifier + "-role.json")
        inherited_role = workflow.with_read_policy(value, ((str(role.parent), (role.name,)),))
        with patch.object(autonomous_review.journal, "read", wraps=autonomous_review.journal.read) as reads:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                autonomous_review.load("author_recovery_proof").successful(
                    self.contract, inherited_role, "api", identifier.removeprefix("auto-review-"), identifier, live=False, guard_path=workflow.guard_path)
            self.assertNotIn(str(role), [str(call.args[0]) for call in reads.call_args_list if call.args])
        status = diagnosis.attach_budget({**result, "repo": "api", "stage": "review"}, self.contract, workflow,
                                         autonomous_review.journal, autonomous_review.phase.agent_operation.runtime_access)
        self.assertEqual("resume", status["diagnosis"]["next_action"], status)
        self.assertEqual(original_deadline.isoformat(), status["diagnosis"]["original_deadline_at"])
        state_hash = identifier.removeprefix("auto-review-")
        reviewer_proof = autonomous_review.load("reviewer_recovery_proof")
        for name in ("agent_operation.py", "recovery_ledger.py", "repo_handoffs.py"):
            dependency = Path(autonomous_review.__file__).with_name(name)
            inherited_dependency = workflow.with_read_policy(value, ((str(dependency.parent), (name,)),))
            with patch("importlib.util.spec_from_file_location", wraps=importlib.util.spec_from_file_location) as loaded:
                with self.assertRaisesRegex(ValueError, "read_excludes"):
                    reviewer_proof.require_chain(self.contract, inherited_dependency, "api", state_hash,
                        identifier + "-retry-1", autonomous_review.journal.now(), timestamp=workflow.timestamp,
                        require=workflow.require, guard_path=workflow.guard_path)
                self.assertNotIn(str(dependency), [str(call.args[1]) for call in loaded.call_args_list if len(call.args) > 1])
        previous = workflow.history(self.run / "api")[-1][2]
        runtime = autonomous_review.phase.agent_operation.runtime_access
        original_guard = runtime.guard
        def guarded(contract, paths):
            if any(Path(path).name == "author_recovery_proof.py" for path in paths):
                raise ValueError("read_excludes")
            return original_guard(contract, paths)
        with patch.object(runtime, "guard", side_effect=guarded), patch.object(
                autonomous_review, "load", wraps=autonomous_review.load) as loaded:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                autonomous_review.select_attempt(self.project, Path(self.contract), value, "api", state_hash, previous)
            self.assertNotIn("author_recovery_proof", [call.args[0] for call in loaded.call_args_list])
        locks = workflow.repo_handoffs.consumer_locks(value, "api", workflow=workflow, journal=autonomous_review.journal)
        descriptors = autonomous_review.journal.acquire_repository_locks(locks)
        worker_lock = os.open(operations / (identifier + ".lock"), os.O_RDWR)
        try:
            fcntl.flock(worker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            proof = autonomous_review.load("reviewer_recovery_proof")
            with self.assertRaises(BlockingIOError):
                proof.require_chain(self.contract, value, "api", state_hash, identifier + "-retry-1",
                                    autonomous_review.journal.now(), timestamp=workflow.timestamp, require=workflow.require,
                                    guard_path=workflow.guard_path, live=True)
        finally:
            os.close(worker_lock)
            for descriptor in descriptors:
                os.close(descriptor)
        worker_lock = os.open(operations / (identifier + ".lock"), os.O_RDWR)
        try:
            fcntl.flock(worker_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, "worker lock is busy"):
                autonomous_review.phase.start(self.project, self.contract, identifier + "-retry-1", "review", "api",
                                               "codex", str(self.executable), "RESULT_MODE=return Review the source")
            self.assertFalse((self.run / "telemetry" / (identifier + "-retry-1-start.json")).exists())
        finally:
            os.close(worker_lock)
        result = {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            time.sleep(.02)
        self.assertEqual("reviewed", result["status"], result)
        self.assertTrue(result["phase_id"].endswith("-retry-1"))
        retry_task = json.loads((operations / (result["phase_id"] + "-task.json")).read_text())
        self.assertEqual(locks, retry_task["locks"])
        retry_phase = json.loads(Path(retry_task["phase_start_path"]).read_text())
        excluded_state = Path(retry_phase["previous_state_path"])
        inherited_state = workflow.with_read_policy(value, ((str(excluded_state.parent), (excluded_state.name,)),))
        agent = autonomous_review.phase.agent_operation
        with patch.object(agent.operation_journal, "read", wraps=agent.operation_journal.read) as reads:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                agent.verify_repair_source(retry_task, inherited_value=inherited_state)
            self.assertNotIn(str(excluded_state), [str(call.args[0]) for call in reads.call_args_list if call.args])
        proof_path = Path(autonomous_review.__file__).with_name("reviewer_recovery_proof.py")
        inherited_proof = workflow.with_read_policy(value, ((str(proof_path.parent), (proof_path.name,)),))
        with patch.object(autonomous_review.phase.agent_operation, "load",
                          wraps=autonomous_review.phase.agent_operation.load) as loaded:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                autonomous_review.phase.agent_operation.verify_repair_source(retry_task, inherited_value=inherited_proof)
            self.assertNotIn("reviewer_recovery_proof", [call.args[0] for call in loaded.call_args_list])
        descriptors = autonomous_review.journal.acquire_repository_locks(retry_task["locks"])
        contender = os.open(locks[0]["path"], os.O_RDWR)
        try:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(contender)
            for descriptor in descriptors:
                os.close(descriptor)
        event = workflow.history(self.run / "api")[-1][2]
        self.assertIn(recovered["recovery_path"], event["artifact_hashes"])
        self.assertIn(recovered["result_path"], event["artifact_hashes"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        result_path = Path(recovered["result_path"])
        original = result_path.read_bytes()
        try:
            result_path.write_text(json.dumps({"status": "available"}))
            with self.assertRaises(ValueError):
                workflow.validate_history(self.contract, "api")
        finally:
            result_path.write_bytes(original)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_reviewer_retry_beyond_technical_limit_requires_recovery_before_dispatch(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 0, "recovery_retries": 1, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        previous = workflow.history(self.run / "api")[-1][1]
        identifier = "auto-review-" + workflow.sha(previous) + "-retry-1"
        with self.assertRaisesRegex(ValueError, "Review host recovery is missing"):
            autonomous_review.phase.start(self.project, self.contract, identifier, "review", "api", "codex",
                                           str(self.executable), "RESULT_MODE=return Review the source")
        self.assertFalse((self.run / "operations" / (identifier + "-intent.json")).exists())
        self.assertFalse((self.run / "operations" / (identifier + "-task.json")).exists())

    def test_completed_reviewer_failure_then_host_recovery_preserves_both_attempts(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "recovery_retries": 1, "deadline_seconds": 86400}
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text("not json")
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        actual_start = autonomous_review.phase.agent_operation.start
        def intercept(*args, **kwargs):
            return None if "-retry-1" in args[1] else actual_start(*args, **kwargs)
        deadline = time.monotonic() + 180
        with patch.object(autonomous_review.phase.agent_operation, "start", side_effect=intercept):
            while time.monotonic() < deadline:
                result = autonomous_review.advance(*args)
                if "-retry-1" in result.get("phase_id", ""):
                    break
                self.assertEqual("running", result["status"], result)
                time.sleep(.02)
            else:
                self.fail("Reviewer retry did not start")
        identifier = result["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("review retry failed before intent")
        result = {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            time.sleep(.02)
        self.assertEqual("blocked", result["status"], result)
        self.executable.chmod(0o644)
        self.addCleanup(self.executable.chmod, 0o755)
        while time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            if (result["status"] not in {"running", "uncertain"} and
                    not (result.get("diagnostic", {}).get("status") == "unverified"
                         and "waiting for repository lock" in result["diagnostic"].get("reason", ""))):
                break
            time.sleep(.02)
        self.assertEqual("unavailable", result.get("dependency_observation", {}).get("status"), result)
        self.executable.chmod(0o755)
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        ledger = autonomous_review.load("recovery_ledger")
        recovered = {"status": "running"}
        while recovered["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            recovered = ledger.recover(self.contract, result["blocker"], "Restored reviewer host executable")
            time.sleep(.02)
        self.assertEqual("recorded", recovered["status"], recovered)
        result = {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            time.sleep(.02)
        self.assertEqual("reviewed", result["status"], result)
        self.assertTrue(result["phase_id"].endswith("-retry-2"))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_recovered_reviewer_rechecks_every_earlier_retired_worker(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "recovery_retries": 1, "deadline_seconds": 86400}
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        operations = self.run / "operations"
        def fail_before_intent(identifier):
            task = json.loads((operations / (identifier + "-task.json")).read_text())
            launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                      "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                      "policy_contract": task["contract_path"]}
            (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (operations / (identifier + "-worker-stderr")).write_text("review worker failed before intent")
        with patch.object(autonomous_review.phase.agent_operation, "start", return_value=None):
            first = autonomous_review.advance(*args)
        original = first["phase_id"]
        fail_before_intent(original)
        deadline = time.monotonic() + 180
        with patch.object(autonomous_review.phase.agent_operation, "start", return_value=None):
            while time.monotonic() < deadline:
                result = autonomous_review.advance(*args)
                if result.get("phase_id") == original + "-retry-1":
                    break
                self.assertEqual("running", result["status"], result)
                time.sleep(.02)
            else:
                self.fail("Reviewer retry did not start")
        failed = result["phase_id"]
        fail_before_intent(failed)
        result = {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            time.sleep(.02)
        self.assertEqual("blocked", result["status"], result)
        self.executable.chmod(0o644)
        self.addCleanup(self.executable.chmod, 0o755)
        while time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            if (result["status"] not in {"running", "uncertain"} and
                    not (result.get("diagnostic", {}).get("status") == "unverified"
                         and "waiting for repository lock" in result["diagnostic"].get("reason", ""))):
                break
            time.sleep(.02)
        self.assertEqual("unavailable", result.get("dependency_observation", {}).get("status"), result)
        self.executable.chmod(0o755)
        ledger = autonomous_review.load("recovery_ledger")
        recovered = {"status": "running"}
        while recovered["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            recovered = ledger.recover(self.contract, result["blocker"], "Restored reviewer host executable")
            time.sleep(.02)
        self.assertEqual("recorded", recovered["status"], recovered)
        value = workflow.contract(self.contract)
        locks = workflow.repo_handoffs.consumer_locks(value, "api", workflow=workflow, journal=autonomous_review.journal)
        descriptors = autonomous_review.journal.acquire_repository_locks(locks)
        first_lock = os.open(operations / (original + ".lock"), os.O_RDWR)
        try:
            fcntl.flock(first_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            proof = autonomous_review.load("reviewer_recovery_proof")
            with self.assertRaises(BlockingIOError):
                proof.require_chain(self.contract, value, "api", original.removeprefix("auto-review-"),
                                    original + "-retry-2", autonomous_review.journal.now(), timestamp=workflow.timestamp,
                                    require=workflow.require, guard_path=workflow.guard_path, live=True)
        finally:
            os.close(first_lock)
            for descriptor in descriptors:
                os.close(descriptor)
        result = {"status": "running"}
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            time.sleep(.02)
        self.assertEqual("reviewed", result["status"], result)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        first_lock = os.open(operations / (original + ".lock"), os.O_RDWR)
        try:
            fcntl.flock(first_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        finally:
            os.close(first_lock)

    def test_exhausted_reviewer_reports_original_host_condition_without_retry(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 0, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        with patch.object(autonomous_review.phase.agent_operation, "start", return_value=None):
            first = autonomous_review.advance(*args)
        self.assertEqual("running", first["status"], first)
        identifier = first["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        (operations / (identifier + "-worker-stderr")).write_text("review worker failed before intent")
        deadline = time.monotonic() + 120
        result = first
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            time.sleep(.02)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("pre-intent", result["failure"])
        self.executable.chmod(0o644)
        self.addCleanup(self.executable.chmod, 0o755)
        observed = autonomous_review.advance(*args)
        self.assertEqual("not-executable", observed["diagnostic"]["condition"], observed)
        self.assertEqual(str(self.executable), observed["diagnostic"]["executable"])
        evidence = observed["diagnostic"]["retirement_evidence"]
        self.assertEqual(identifier, json.loads(Path(evidence["path"]).read_text())["phase_id"])
        self.assertEqual((0, 0), (observed["technical_retries_used"], observed["technical_retries_limit"]))
        self.assertFalse(list(operations.glob(identifier + "-retry-*-task.json")))
        value = workflow.contract(self.contract)
        locks = workflow.repo_handoffs.consumer_locks(value, "api", workflow=workflow, journal=autonomous_review.journal)
        descriptors = autonomous_review.journal.acquire_repository_locks(locks)
        try:
            started = time.monotonic()
            busy = autonomous_review.advance(*args)
            self.assertLess(time.monotonic() - started, 5)
            self.assertEqual("unverified", busy["diagnostic"]["status"], busy)
        finally:
            for descriptor in descriptors:
                os.close(descriptor)
        self.source.write_text("unrelated change\n")
        changed = autonomous_review.advance(*args)
        self.assertEqual("unverified", changed["diagnostic"]["status"], changed)

    def test_reviewer_retry_is_sealed_and_rejects_diagnostic_tampering(self):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 2, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        with patch.object(autonomous_review.phase.agent_operation, "start", return_value=None):
            first = autonomous_review.advance(*args)
        self.assertEqual("running", first["status"], first)
        identifier = first["phase_id"]
        operations = self.run / "operations"
        task = json.loads((operations / (identifier + "-task.json")).read_text())
        launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                  "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                  "policy_contract": task["contract_path"]}
        (operations / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
        diagnostic = operations / (identifier + "-worker-stderr")
        diagnostic.write_text("review worker failed before intent")
        deadline, result = time.monotonic() + 120, first
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            result = autonomous_review.advance(*args)
            time.sleep(.02)
        self.assertEqual("reviewed", result["status"], result)
        self.assertTrue(result["phase_id"].endswith("-retry-1"), result)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        with self.assertRaisesRegex(ValueError, "already been retired"):
            autonomous_review.journal.start_worker(operations, identifier, task["argv"], self.project, task["prompt"],
                                                   locks=task["locks"], policy_contract=self.contract)
        diagnostic.write_text("tampered")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([ReviewPreintentRetryTests("test_reviewer_retry_is_sealed_and_rejects_diagnostic_tampering"),
                               ReviewPreintentRetryTests("test_recovered_review_phase_locks_repository_before_boundary"),
                               ReviewPreintentRetryTests("test_retry_classifier_is_guarded_before_import"),
                               ReviewPreintentRetryTests("test_exhausted_reviewer_reports_original_host_condition_without_retry"),
                               ReviewPreintentRetryTests("test_corrected_reviewer_host_continues_same_run_and_seals_recovery"),
                               ReviewPreintentRetryTests("test_reviewer_retry_beyond_technical_limit_requires_recovery_before_dispatch"),
                               ReviewPreintentRetryTests("test_completed_reviewer_failure_then_host_recovery_preserves_both_attempts"),
                               ReviewPreintentRetryTests("test_recovered_reviewer_rechecks_every_earlier_retired_worker")])
