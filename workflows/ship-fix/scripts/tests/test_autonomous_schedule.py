"""Exercise scheduling against actual lifecycle states and detached steps."""

from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from lifecycle_fixtures import LifecycleFixture
from lifecycle_context import workflow
from test_autonomous_implementation import author_script
from test_autonomous_repair import repair_script
from test_autonomous_gate_repair import gate_repair_script


HERE = Path(__file__).resolve().parents[2] / "lib"
spec = importlib.util.spec_from_file_location("test_autonomous_schedule", HERE / "autonomous_schedule.py")
schedule = importlib.util.module_from_spec(spec)
spec.loader.exec_module(schedule)
spec = importlib.util.spec_from_file_location("test_autonomous_supervisor", HERE / "autonomous_supervisor.py")
supervisor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(supervisor)
spec = importlib.util.spec_from_file_location("test_autonomous_planner", HERE / "autonomous_planner.py")
planner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(planner)
spec = importlib.util.spec_from_file_location("test_autonomous_bootstrap", HERE / "autonomous_bootstrap.py")
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
spec = importlib.util.spec_from_file_location("test_schedule_archive_coverage", HERE / "archive_coverage.py")
archive_coverage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive_coverage)
spec = importlib.util.spec_from_file_location("test_schedule_archive_review", HERE / "autonomous_archive_review.py")
archive_review = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive_review)
spec = importlib.util.spec_from_file_location("test_schedule_archive_transaction", HERE / "archive_transaction.py")
archive_transaction = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive_transaction)
spec = importlib.util.spec_from_file_location("test_schedule_archive_evidence", HERE / "archive_evidence.py")
archive_evidence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive_evidence)
spec = importlib.util.spec_from_file_location("test_schedule_archive_guard", HERE / "archive_certificate_guard.py")
archive_guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive_guard)


class AutonomousScheduleTests(LifecycleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.run = self.run.resolve()
        self.contract = str(Path(self.contract).resolve())
        self.project = self.root / "project"
        (self.project / ".agents/workflows").mkdir(parents=True)
        (self.project / ".agents/workflows/ship-fix").symlink_to(HERE.parent, target_is_directory=True)
        source = HERE.parents[2]
        shutil.copytree(source / "roles", self.project / ".agents/roles")
        shutil.copytree(source / "platforms", self.project / ".agents/platforms")
        shutil.copy(source / "install/templates/agent-models.yaml", self.project / ".agents/agent-models.yaml")
        sync = subprocess.run([sys.executable, "-I", "-B", schedule.review.MODELS, "sync", "--host", "codex"],
                              cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, sync.returncode, sync.stderr)
        self.executable = self.project / "codex"
        self.response = self.project / "response.json"
        self.executable.write_text('#!' + sys.executable + '\n'
            'import json,pathlib,sys\nsys.stdin.read()\nanswer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
            'for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n')
        self.executable.chmod(0o755)
        self.now = datetime.now(timezone.utc)
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": (self.now - timedelta(minutes=1)).isoformat(),
                              "review_fix_limit": 8, "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True}
        self.c["required_gates"]["api"][0].pop("command")
        self.c["required_gates"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('gate passed')"]
        self.save("contract.json", self.c)
        self.meta = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix", "repos": ["api"],
                     "started_at": (self.now - timedelta(seconds=1)).isoformat(),
                     "description": "Fix the original scenario"}
        self.save("run.json", self.meta)

    def step(self, **kwargs):
        return schedule.step(self.project, self.contract, "codex", str(self.executable), **kwargs)

    def test_supervisor_persists_scope_reconciliation_diagnostics(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        lock_path = directory / "supervisor.lock"
        lock_path.touch()
        control_path = directory / "supervisor-control.lock"
        control_path.touch()
        control_path.chmod(0o600)
        lock = os.open(lock_path, os.O_RDWR)
        self.addCleanup(os.close, lock)
        config = {"contract_path": self.contract, "contract_sha256": workflow.sha(self.contract),
                  "project_root": str(self.project), "host": "codex", "executable": str(self.executable),
                  "control_device": control_path.stat().st_dev, "control_inode": control_path.stat().st_ino}
        supervisor.journal.publish(directory / "supervisor-config.json", config)
        result = {"status": "blocked", "reason": "scope retries exhausted", "unregistered_paths": ["new.txt"],
                  "scenario_observation": "unavailable",
                  "technical_retries_used": 0, "scope_reconciliation_retries_used": 2,
                  "scope_reconciliation_retries_limit": 2}
        with patch.object(supervisor.schedule, "step", return_value=result):
            supervisor.worker(config, lock)
        saved = json.loads((directory / "supervisor-status.json").read_text())
        for key, value in result.items():
            self.assertEqual(value, saved[key])

    def test_supervisor_stops_before_first_scheduler_step(self):
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        lock_path, control_path = directory / "supervisor.lock", directory / "supervisor-control.lock"
        lock_path.touch()
        control_path.touch()
        control_path.chmod(0o600)
        lock = os.open(lock_path, os.O_RDWR)
        self.addCleanup(os.close, lock)
        config = {"contract_path": self.contract, "contract_sha256": workflow.sha(self.contract),
                  "project_root": str(self.project), "host": "codex", "executable": str(self.executable),
                  "control_device": control_path.stat().st_dev, "control_inode": control_path.stat().st_ino}
        supervisor.journal.publish(directory / "supervisor-config.json", config)
        supervisor.journal.publish(directory / "supervisor-stop.json", {"requested": True})
        with patch.object(supervisor.schedule, "step") as step:
            supervisor.worker(config, lock)
            step.assert_not_called()
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("stopped", saved["status"])

    def controller_recovery_fixture(self, limit):
        self.c["autonomy"]["technical_retries"] = limit
        self.save("contract.json", self.c)
        directory = Path(self.contract).parent / "operations"
        directory.mkdir(exist_ok=True)
        lock_path, control_path = directory / "supervisor.lock", directory / "supervisor-control.lock"
        lock_path.touch()
        control_path.touch()
        control_path.chmod(0o600)
        lock = os.open(lock_path, os.O_RDWR)
        self.addCleanup(os.close, lock)
        config = {"contract_path": self.contract, "contract_sha256": workflow.sha(self.contract),
                  "project_root": str(self.project), "host": "codex", "executable": str(self.executable),
                  "control_device": control_path.stat().st_dev, "control_inode": control_path.stat().st_ino}
        supervisor.journal.publish(directory / "supervisor-config.json", config)
        return directory, config, lock

    def test_controller_retries_transient_exceptions_without_fabricating_success(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        responses = [OSError("temporary IO failure"), OSError("temporary IO failure"), {"status": "completed"}]
        with patch.object(supervisor.schedule, "step", side_effect=responses) as step, \
             patch.object(supervisor.time, "sleep"), patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        self.assertEqual(3, step.call_count)
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("completed", saved["status"])
        attempts = sorted((directory / "controller-recovery").glob("*/attempt-*.json"))
        self.assertEqual(2, len(attempts))
        first, second = [json.loads(path.read_text()) for path in attempts]
        self.assertEqual(workflow.sha(attempts[0]), second["previous_sha256"])
        self.assertEqual(first["anchor_sha256"], second["anchor_sha256"])
        self.assertFalse(workflow.history(self.run / "api"))

    def test_controller_exception_budget_survives_restart(self):
        directory, config, lock = self.controller_recovery_fixture(1)
        with patch.object(supervisor.schedule, "step", side_effect=ValueError("persistent issue")) as step, \
             patch.object(supervisor.time, "sleep"), patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
            self.assertEqual(2, step.call_count)
            supervisor.worker(config, lock)
            self.assertEqual(3, step.call_count)
        saved = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("blocked", saved["status"])
        self.assertEqual("persistent issue", saved["reason"])
        self.assertEqual(1, saved["controller_retries_used"])
        self.assertEqual(1, saved["controller_retries_limit"])
        self.assertEqual(3, len(list((directory / "controller-recovery").glob("*/attempt-*.json"))))

    def test_controller_does_not_retry_reported_substantive_blocker(self):
        directory, config, lock = self.controller_recovery_fixture(3)
        with patch.object(supervisor.schedule, "step", return_value={"status": "blocked", "reason": "missing permission"}) as step:
            supervisor.worker(config, lock)
        self.assertEqual(1, step.call_count)
        self.assertFalse((directory / "controller-recovery").exists())
        self.assertEqual("missing permission", json.loads((directory / "supervisor-status.json").read_text())["reason"])

    def test_controller_retry_budget_moves_only_after_durable_lifecycle_progress(self):
        directory, config, lock = self.controller_recovery_fixture(1)
        calls = []
        def step(*_args, **_kwargs):
            calls.append(None)
            if len(calls) in {1, 3}:
                raise OSError("temporary IO failure")
            if len(calls) == 2:
                self.ready()
                return {"status": "running"}
            return {"status": "blocked", "reason": "test stop"}
        with patch.object(supervisor.schedule, "step", side_effect=step), \
             patch.object(supervisor.time, "sleep"), patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        self.assertEqual(4, len(calls))
        attempts = list((directory / "controller-recovery").glob("*/attempt-1.json"))
        self.assertEqual(2, len(attempts))
        self.assertEqual("ready", workflow.history(self.run / "api")[-1][2]["status"])

    def test_controller_source_drift_does_not_reset_retry_budget(self):
        directory, config, lock = self.controller_recovery_fixture(1)
        calls = []
        def step(*_args, **_kwargs):
            calls.append(None)
            if len(calls) == 2:
                self.source.write_text("unrelated work\n")
            raise OSError("temporary IO failure")
        with patch.object(supervisor.schedule, "step", side_effect=step), \
             patch.object(supervisor.time, "sleep"), patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        self.assertEqual(2, len(calls))
        self.assertEqual("unrelated work\n", self.source.read_text())
        self.assertEqual("blocked", json.loads((directory / "supervisor-status.json").read_text())["status"])

    def test_controller_changing_exception_reason_does_not_reset_budget(self):
        directory, config, lock = self.controller_recovery_fixture(1)
        with patch.object(supervisor.schedule, "step", side_effect=[OSError("first issue"), ValueError("different issue")]) as step, \
             patch.object(supervisor.time, "sleep"), patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        self.assertEqual(2, step.call_count)
        result = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("blocked", result["status"])
        self.assertEqual("different issue", result["reason"])
        self.assertEqual(1, result["controller_retries_used"])

    def test_controller_recovery_preserves_interrupted_publication_temporary(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        responses = [OSError("temporary IO failure"), {"status": "blocked", "reason": "test stop"}]
        with patch.object(supervisor.schedule, "step", side_effect=responses), \
             patch.object(supervisor.time, "sleep"), patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        recovery = next((directory / "controller-recovery").iterdir())
        temporary = recovery / (".operation-" + "a" * 32 + ".tmp")
        temporary.write_bytes(b"preserve")
        with patch.object(supervisor.schedule, "step", side_effect=responses), \
             patch.object(supervisor.time, "sleep"), patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        self.assertEqual(b"preserve", temporary.read_bytes())
        self.assertEqual(2, len(list(recovery.glob("attempt-*.json"))))

    def test_controller_recovery_does_not_follow_symlinked_history(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        outside = self.root / "outside-recovery"
        outside.mkdir()
        (outside / "user-file").write_text("preserve")
        (directory / "controller-recovery").symlink_to(outside, target_is_directory=True)
        with patch.object(supervisor.schedule, "step", side_effect=OSError("temporary IO failure")), \
             patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        result = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("blocked", result["status"])
        self.assertIn("recovery_error", result)
        self.assertEqual("preserve", (outside / "user-file").read_text())
        self.assertEqual(["user-file"], [item.name for item in outside.iterdir()])

    def test_controller_recovery_respects_inherited_read_exclusion(self):
        self.c["inherited_read_policy"] = {"repo_paths": {"workspace": str(self.root)},
                                            "read_excludes": {"workspace": ["run-1/operations/controller-recovery"]}}
        directory, config, lock = self.controller_recovery_fixture(2)
        excluded = directory / "controller-recovery"
        excluded.mkdir()
        (excluded / "private").write_text("preserve")
        with patch.object(supervisor.schedule, "step", side_effect=OSError("temporary IO failure")), \
             patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        result = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("blocked", result["status"])
        self.assertIn("read_excludes", result["recovery_error"])
        self.assertEqual("preserve", (excluded / "private").read_text())
        self.assertEqual(["private"], [item.name for item in excluded.iterdir()])

    def test_controller_recovery_rejects_rewritten_attempt_history(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        responses = [OSError("first"), OSError("second"), {"status": "blocked", "reason": "test stop"}]
        with patch.object(supervisor.schedule, "step", side_effect=responses), \
             patch.object(supervisor.time, "sleep"), patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        attempts = sorted((directory / "controller-recovery").glob("*/attempt-*.json"))
        self.assertEqual(2, len(attempts))
        changed = json.loads(attempts[0].read_text())
        changed["message"] = "rewritten"
        attempts[0].write_text(json.dumps(changed))
        with patch.object(supervisor.schedule, "step", side_effect=OSError("third")), \
             patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        result = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("blocked", result["status"])
        self.assertIn("history changed", result["recovery_error"])
        self.assertEqual(2, len(list((directory / "controller-recovery").glob("*/attempt-*.json"))))

    def test_controller_recovery_rejects_contract_change_during_state_observation(self):
        directory, config, _ = self.controller_recovery_fixture(2)
        recovery = supervisor.load("controller_recovery")
        def mutate(*_args, **_kwargs):
            Path(self.contract).write_text("{}")
            raise OSError("read interrupted")
        with patch.object(supervisor.workflow, "contract", side_effect=mutate):
            with self.assertRaisesRegex(ValueError, "contract changed"):
                recovery.record(self.contract, config["contract_sha256"], OSError("transient"),
                                workflow=supervisor.workflow, journal=supervisor.journal, runtime=supervisor.runtime)
        self.assertFalse((directory / "controller-recovery").exists())

    def test_controller_recovers_exception_then_runs_real_checks_and_review(self):
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        directory, config, lock = self.controller_recovery_fixture(2)
        self.ready()
        self.source.write_text("after\n")
        matrix = self.save("matrix-recovery.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "correct output",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        self.move("implemented", matrix_path=matrix, original_agent_id="original-1")
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        real_step = supervisor.schedule.step
        calls = []
        interrupted = []
        def transient(*args, **kwargs):
            calls.append(None)
            result = real_step(*args, **kwargs)
            if result.get("status") == "pre-review-passed" and not interrupted:
                interrupted.append(None)
                raise OSError("controller lost the published result")
            return result
        with patch.object(supervisor.schedule, "step", side_effect=transient), \
             patch.object(supervisor.traceback, "print_exc"):
            supervisor.worker(config, lock)
        result = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("gates-passed", result["stage"])
        self.assertGreater(len(calls), 1)
        self.assertEqual(1, len(interrupted))
        self.assertEqual(1, len(list((directory / "controller-recovery").glob("*/attempt-*.json"))))
        self.assertEqual(["implemented", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in workflow.history(self.run / "api")[-4:]])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_exception_does_not_duplicate_an_inflight_reviewer(self):
        directory, config, lock = self.controller_recovery_fixture(2)
        self.ready()
        self.source.write_text("after\n")
        matrix = self.save("matrix-inflight.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "correct output",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        self.move("implemented", matrix_path=matrix, original_agent_id="original-1")
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        marker, release = self.project / "review-started", self.project / "review-release"
        code = self.executable.read_text().replace('sys.stdin.read()\n',
            'sys.stdin.read()\nimport time\npathlib.Path(' + repr(str(marker)) + ').touch()\n'
            'while not pathlib.Path(' + repr(str(release)) + ').exists(): time.sleep(.05)\n', 1)
        self.executable.write_text(code)
        self.addCleanup(release.touch)
        real_step, injected, errors = supervisor.schedule.step, [], []
        def transient(*args, **kwargs):
            result = real_step(*args, **kwargs)
            if (not injected and result.get("status") == "running"
                    and str(result.get("phase_id", "")).startswith("auto-review-")):
                injected.append(None)
                raise OSError("controller lost the reviewer launch result")
            return result
        def run_worker():
            try:
                supervisor.worker(config, lock)
            except Exception as error:
                errors.append(error)
        with patch.object(supervisor.schedule, "step", side_effect=transient), \
             patch.object(supervisor.traceback, "print_exc"):
            thread = threading.Thread(target=run_worker, daemon=True)
            thread.start()
            deadline = time.monotonic() + 120
            while not marker.exists() and not errors and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertTrue(marker.exists(), errors)
            release.touch()
            thread.join(timeout=120)
        self.assertFalse(thread.is_alive())
        self.assertEqual([], errors)
        self.assertEqual(1, len(injected))
        self.assertEqual(1, len(list(directory.glob("auto-review-*-intent.json"))))
        result = json.loads((directory / "supervisor-status.json").read_text())
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("gates-passed", result["stage"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_completion_dispatches_whole_plan_review_only_for_ship(self):
        contract = Path(self.contract)
        with patch.object(schedule, "completion_status", return_value={"status": "completed"}), \
             patch.object(schedule.archive_review, "advance") as reviewer:
            self.assertEqual("completed", schedule.completion_step(self.project, contract, {}, "codex", str(self.executable))["status"])
            reviewer.assert_not_called()
        with patch.object(schedule, "completion_status", return_value={"status": "blocked", "stage": "archive"}), \
             patch.object(schedule.archive_review, "advance", return_value={"status": "running"}) as reviewer:
            self.assertEqual("running", schedule.completion_step(self.project, contract, {}, "codex", str(self.executable))["status"])
            self.assertIs(reviewer.call_args.kwargs["verify_completion"], schedule.completion_status)

    def test_ship_archive_coverage_uses_real_completion_evidence(self):
        self.exercise_ship_archive_coverage(pending=True)

    def test_ship_prepares_fully_covered_plan_for_archival(self):
        self.exercise_ship_archive_coverage(pending=False)

    def test_ship_archives_in_non_git_project_repository(self):
        self.repo = self.project
        self.source = self.project / "source.txt"
        self.source.write_text("initial\n")
        self.exercise_ship_archive_coverage(pending=False)

    def test_ship_archives_in_non_git_project_repository_without_concurrent_edit(self):
        self.repo = self.project
        self.source = self.project / "source.txt"
        self.source.write_text("initial\n")
        self.exercise_ship_archive_coverage(pending=False, mutate_index=False)

    def test_changed_index_is_not_completed_before_independent_rereview(self):
        self.repo = self.project
        self.source = self.project / "source.txt"
        self.source.write_text("initial\n")
        self.exercise_ship_archive_coverage(pending=False, gate_index=True)

    def test_ship_ignores_another_runs_mutable_history(self):
        self.repo = self.project
        self.source = self.project / "source.txt"
        self.source.write_text("initial\n")
        self.exercise_ship_archive_coverage(pending=False, other_run=True)

    def exercise_ship_archive_coverage(self, *, pending, mutate_index=True, gate_index=False, other_run=False):
        run = self.project / "plans/.ship-runs/archive-coverage"
        plan = self.project / "plans/approved.md"
        plan.parent.mkdir(parents=True, exist_ok=True)
        if other_run:
            other_state = plan.parent / ".fix-runs/other/state.json"
            other_state.parent.mkdir(parents=True, exist_ok=True)
            other_state.write_text("initial state")
        plan.write_text("# Approved plan\nImplement the scoped behavior. [design](guide.md)\n"
                        + ("Migrate the remaining data.\n" if pending else ""))
        if not pending:
            (self.project / "README.md").write_text("[approved plan](plans/approved.md#section)\n")
            (self.project / "notes.md").write_text("Example filename: `approved.md`\n")
        check = lambda identifier: {"id": identifier, "kind": "empirical", "verification": "command passes",
                                    "argv": [sys.executable, "-I", "-B", "-c", "print('passed')"]}
        proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(plan.read_bytes()).hexdigest(),
            "contract": {"criteria": [{"id": "ac-1", "mandatory": True, "repos": ["api"], "kind": "static",
                "requirement": "Implement the scoped behavior", "source": "approved plan", "verification": "inspect source",
                "environment": "fixture", "data_scope": "null"}], "required_gates": {"api": [check("gate.tests")]},
                "pre_review_checks": {"api": [check("early.tests")]}, "preflight_checks": {"api": [check("env.tests")]},
                "prerequisites": [], "cross_repo_contracts": [], "budget_work_items": {"api": "archive-coverage"}},
            "scopes": {"api": {"scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []}}}
        body = json.loads(Path(self.review()).read_text())
        body["coverage"]["mandatory_passes"] = [{"id": name, "status": "inspected", "reason": "checked",
                                                   "sites": ["source.txt"]} for name in ("logic", "security", "coverage")]
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        checked = {"assessment": {"requirements_match": True, "criteria": [{"criterion_id": "ac-1",
            "implementation": "met", "verification": "verified", "reason": "inspected source",
            "evidence_paths": ["evidence:inspection-1"]}]}, "static_evidence": [{"id": "inspection-1",
            "criterion_id": "ac-1", "assertion": "correct source", "sites": ["source.txt"],
            "environment": "fixture", "data_scope": "null"}]}
        archive_rows = [{"excerpt": "Implement the scoped behavior.", "status": "verified",
                         "criterion_ids": ["ac-1"], "reason": "Accepted with evidence.", "selected": True}]
        if pending:
            archive_rows.append({"excerpt": "Migrate the remaining data.", "status": "pending",
                                 "criterion_ids": [], "reason": "Outside this run.", "selected": False})
        legacy_rows = [{key: value for key, value in row.items() if key != "selected"} for row in archive_rows]
        dispatch = ('\nif prompt.startswith("RESULT_MODE=proposal"):\n'
                    '    answer=' + repr(json.dumps(proposal)) + '\n    role="planner-id"\n'
                    'elif prompt.startswith("RESULT_MODE=archive-coverage"):\n'
                    '    ctx=json.loads(prompt.split("Inputs (JSON):\\n",1)[1].splitlines()[0])\n'
                    '    answer=json.dumps({"schema_version":2,"plan_sha256":ctx["PLAN_SHA256"],'
                    '"certificate_sha256":ctx["COMPLETION_SHA256"],"whole_plan_inspected":True,"selected_scope_inspected":True,'
                    '"requirements":' + repr(archive_rows) + '})\n'
                    '    if "-retry-" not in prompt:\n'
                    '        answer=' + ('json.dumps({"schema_version":1,"plan_sha256":ctx["PLAN_SHA256"],'
                        '"certificate_sha256":ctx["COMPLETION_SHA256"],"whole_plan_inspected":True,'
                        '"requirements":' + repr(legacy_rows) + '})' if pending else repr("invalid json")) + '\n'
                    '    role="archive-checker-id"\n'
                    'elif prompt.startswith("RESULT_MODE=archive-index-selection"):\n'
                    + (('    import time\n    marker=pathlib.Path(' + repr(str(run / "index-checking")) + ')\n'
                        '    release=pathlib.Path(' + repr(str(run / "index-release")) + ')\n'
                        '    marker.touch()\n    while not release.exists(): time.sleep(.02)\n') if gate_index else '') +
                    '    import time\n'
                    '    if "-retry-" not in prompt: time.sleep(2)\n'
                    '    ctx=json.loads(prompt.split("Inputs (JSON):\\n",1)[1].splitlines()[0])\n'
                    '    inventory=json.loads(pathlib.Path(ctx["INVENTORY_PATH"]).read_text())\n'
                    '    rows=[{"path":item["path"],"before_sha256":item["before_sha256"],'
                    '"decision":"update" if pathlib.Path(item["path"]).name=="README.md" else "ignore",'
                    '"reason":"Index link" if pathlib.Path(item["path"]).name=="README.md" else "Code example"}'
                    ' for item in inventory["documents"]]\n'
                    '    answer=json.dumps({"schema_version":1,"inventory_sha256":ctx["INVENTORY_SHA256"],'
                    '"whole_inventory_inspected":True,"documents":rows})\n    role="index-checker-id"\n'
                    'elif prompt.startswith("Bound assessment inputs"):\n'
                    '    answer=json.dumps(' + repr(checked) + ')\n    role="checker-id"\n'
                    'elif prompt.startswith("Bound review inputs"):\n'
                    '    ctx=json.loads(prompt.splitlines()[1]); state=json.loads(pathlib.Path(ctx["state_path"]).read_text())\n'
                    '    review=json.loads(pathlib.Path(' + repr(str(self.response)) + ').read_text())\n'
                    '    review["review"]["source_fingerprint"]=state["source_fingerprint"]\n'
                    '    answer=json.dumps(review)\n    role="reviewer-id"\n'
                    'else:\n    role=None\n'
                    'if role:\n'
                    '    for e in [{"type":"thread.started","thread_id":role},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                    '    sys.exit(0)\n')
        writer = author_script().replace('"criterion_id":"fix.ac-1"', '"criterion_id":"ac-1"')
        self.executable.write_text(writer.replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatch))
        args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto",
                "--workflow", "ship", "--run-dir", str(run), "--plan-path", str(plan), "--request", "Implement the first requirement",
                "--authorization", "Run autonomously", "--approved-at", (self.now - timedelta(minutes=1)).isoformat(),
                "--repositories", json.dumps([{"id": "api", "path": str(self.repo)}]),
                "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--host", "codex", "--executable", str(self.executable)]
        result = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=30)
        self.assertEqual(0, result.returncode, result.stderr)
        contract = str(run / "contract.json")
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline and not (run / "operations/supervisor-config.json").exists():
            time.sleep(.05)
        self.assertTrue((run / "operations/supervisor-config.json").exists(), "controller was not started")
        self.addCleanup(supervisor.stop, contract)
        deadline = time.monotonic() + 480
        changed_index = False
        changed_other = False
        while time.monotonic() < deadline:
            outcome = supervisor.status(contract)
            if other_run and not changed_other and list((run / "api").glob("state-*.json")):
                other_state.write_text("updated by another run")
                changed_other = True
            if (mutate_index and not pending and not changed_index
                    and list((run / "operations").glob("auto-index-review-*-task.json"))):
                with (self.project / "README.md").open("a") as handle:
                    handle.write("Concurrent edit.\n")
                changed_index = True
                if gate_index:
                    marker = run / "index-checking"
                    until = time.monotonic() + 60
                    while not marker.exists() and time.monotonic() < until:
                        time.sleep(.02)
                    self.assertTrue(marker.exists())
                    with patch.object(schedule.archive_review, "scope_status", return_value={"status": "completed"}):
                        interim = schedule.completion_status(Path(contract), workflow.contract(contract))
                    self.assertEqual(("blocked", "archive"), (interim.get("status"), interim.get("stage")), interim)
                    (run / "index-release").touch()
            if outcome["status"] in {"blocked", "completed"}:
                break
            time.sleep(.05)
        if not pending:
            self.assertEqual(mutate_index, changed_index)
            if other_run:
                self.assertTrue(changed_other)
            if outcome.get("status") == "blocked" and self.repo == self.project:
                value = workflow.contract(contract)
                event = workflow.history(run / "api")[-1][2]
                observation = json.loads(Path(event["non_git_observation_path"]).read_text())["source"]
                current = workflow.capture_non_git_inventory(value, "api")
                differences = sorted(name for name in set(observation["files"]) | set(current["files"])
                                     if observation["files"].get(name) != current["files"].get(name))
                outcome["inventory_differences"] = differences
            self.assertEqual(("completed", "archived"), (outcome.get("status"), outcome.get("archive_status")), outcome)
            self.assertFalse(plan.exists())
            archived = Path(outcome["archive_path"])
            self.assertEqual(self.project / "plans/done/approved.md", archived)
            self.assertIn("[design](../guide.md)", archived.read_text())
            self.assertEqual("[approved plan](plans/done/approved.md#section)\n" + ("Concurrent edit.\n" if mutate_index else ""),
                             (self.project / "README.md").read_text())
            self.assertEqual("Example filename: `approved.md`\n", (self.project / "notes.md").read_text())
            receipt = json.loads(Path(outcome["publication_path"]).read_text())
            intent = json.loads(Path(receipt["transaction_path"]).read_text())
            selected = json.loads(Path(intent["selection_path"]).read_text())
            self.assertEqual([str(self.project / "README.md")], selected["result"]["update_paths"])
            self.assertEqual([str(self.project / "notes.md")], selected["result"]["ignored_paths"])
            if mutate_index:
                self.assertTrue(selected["phase_id"].endswith("-retry-1"))
                self.assertEqual(1, selected["technical_retries_used"])
                prior_index_id = selected["phase_id"].removesuffix("-retry-1")
                self.assertIn(str(run / "telemetry" / (prior_index_id + "-end.json")), selected["artifact_hashes"])
            value = workflow.contract(contract)
            self.assertEqual("archived", value["_archive"]["status"])
            def verify():
                return archive_evidence.verify_artifacts(contract, value, intent["preparation_path"],
                                                         intent["inventory_path"], intent["selection_path"])
            self.assertEqual("ready", verify()["status"])
            selection_path = Path(intent["selection_path"])
            selection_bytes = selection_path.read_bytes()
            selection_path.write_bytes(selection_bytes + b" ")
            try:
                with self.assertRaises(ValueError):
                    verify()
            finally:
                selection_path.write_bytes(selection_bytes)
            transcript = run / "operations" / (selected["phase_id"] + "-stdout")
            transcript_bytes = transcript.read_bytes()
            transcript.write_bytes(transcript_bytes + b"tampered")
            try:
                with self.assertRaises(ValueError):
                    verify()
            finally:
                transcript.write_bytes(transcript_bytes)
            with patch.object(archive_evidence.links_v1, "rebase", return_value="forged"):
                with self.assertRaisesRegex(ValueError, "preview differs"):
                    verify()
            publication = Path(outcome["publication_path"])
            publication_bytes = publication.read_bytes()
            ready = json.loads((run / "archive/publication-ready.json").read_text())
            temporary = Path(ready["temporary_path"])
            self.assertTrue(temporary.exists())
            self.assertTrue(os.path.samefile(archived, temporary))
            publication.unlink()
            recovering = workflow.contract(contract)
            self.assertEqual("recovery-required", recovering["_archive"]["status"])
            resumed = schedule.archive_publication.advance(self.project, Path(contract), recovering,
                                                            verify_completion=schedule.completion_status)
            self.assertEqual("archived", resumed["archive_status"])
            self.assertEqual(publication_bytes, publication.read_bytes())
            self.assertTrue(temporary.exists())
            status_command = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                              "status", "--contract", contract]
            checked = subprocess.run(status_command, cwd=self.project, capture_output=True, text=True, timeout=90)
            self.assertEqual(0, checked.returncode, checked.stderr)
            self.assertEqual("archived", json.loads(checked.stdout)["archive_status"])
            automatic_status = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                                "auto-status", "--bootstrap-dir", json.loads(result.stdout)["bootstrap_dir"],
                                "--repositories", args[args.index("--repositories") + 1],
                                "--read-policy", args[args.index("--read-policy") + 1]]
            checked_auto = subprocess.run(automatic_status, cwd=self.project, capture_output=True, text=True, timeout=90)
            self.assertEqual(0, checked_auto.returncode, checked_auto.stderr)
            self.assertEqual("archived", json.loads(checked_auto.stdout)["archive_status"])
            rejoined = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=90)
            self.assertEqual(0, rejoined.returncode, rejoined.stderr)
            self.assertEqual(("completed", "archived"), (json.loads(rejoined.stdout)["status"],
                                                          json.loads(rejoined.stdout)["archive_status"]))
            self.assertFalse(plan.exists())
            alternate = list(args)
            alternate_run = self.project / "plans/.ship-runs/alternate-name"
            alternate[alternate.index("--run-dir") + 1] = str(alternate_run)
            rejoined_other_name = subprocess.run(alternate, cwd=self.project, capture_output=True, text=True, timeout=90)
            self.assertEqual(0, rejoined_other_name.returncode, rejoined_other_name.stderr)
            self.assertEqual(contract, json.loads(rejoined_other_name.stdout)["contract_path"])
            self.assertFalse(alternate_run.exists())
            index_path = self.project / "README.md"
            index_bytes = index_path.read_bytes()
            index_path.write_bytes(index_bytes + b"later edit\n")
            try:
                updated_index = subprocess.run(status_command, cwd=self.project, capture_output=True, text=True, timeout=90)
                self.assertEqual(0, updated_index.returncode, updated_index.stderr)
                self.assertEqual("archived", json.loads(updated_index.stdout)["archive_status"])
            finally:
                index_path.write_bytes(index_bytes)
            archived_bytes = archived.read_bytes()
            archived.write_bytes(archived_bytes + b"tampered")
            try:
                stale = subprocess.run(status_command, cwd=self.project, capture_output=True, text=True, timeout=90)
                self.assertNotEqual(0, stale.returncode)
                stale_auto = subprocess.run(automatic_status, cwd=self.project, capture_output=True, text=True, timeout=90)
                self.assertNotEqual(0, stale_auto.returncode)
            finally:
                archived.write_bytes(archived_bytes)
            return
        self.assertEqual(("completed", "not-archived"), (outcome.get("status"), outcome.get("archive_status")), outcome)
        self.assertIn("assessment_path", outcome)
        self.assertEqual(["Migrate the remaining data."] if pending else [], outcome["pending_requirements"])
        certificate = json.loads((run / "completion.json").read_text())
        accepted = archive_coverage.certified_criteria(contract, workflow.contract(contract), certificate, workflow=workflow)
        self.assertEqual(frozenset({"ac-1"}), accepted)
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            reviewed = archive_review.advance(self.project, contract, "codex", str(self.executable), verify_models=False,
                                               verify_completion=schedule.completion_status)
            if reviewed["status"] not in {"running", "uncertain"}:
                break
            time.sleep(.05)
        self.assertEqual(("completed", "not-archived"), (reviewed.get("status"), reviewed.get("archive_status")), reviewed)
        record = json.loads(Path(reviewed["assessment_path"]).read_text())
        self.assertEqual("scope-complete", record["result"]["status"])
        self.assertEqual(["Migrate the remaining data."], record["result"]["pending_requirements"])
        self.assertTrue(record["phase_id"].endswith("-retry-1"))
        prior = record["phase_id"].removesuffix("-retry-1")
        self.assertIn(str(run / "telemetry" / (prior + "-end.json")), record["artifact_hashes"])
        self.assertTrue(plan.is_file())
        self.assertEqual("not-archived", reviewed["archive_status"])
        self.assertEqual("completed", schedule.completion_status(Path(contract), workflow.contract(contract))["status"])
        pointer = run / "archive/scope-completion.json"
        pointer_bytes = pointer.read_bytes()
        altered = json.loads(pointer_bytes)
        altered["report_sha256"] = "0" * 64
        pointer.write_text(json.dumps(altered))
        try:
            with self.assertRaises(ValueError):
                schedule.completion_status(Path(contract), workflow.contract(contract))
        finally:
            pointer.write_bytes(pointer_bytes)
        metadata_path = run / "run.json"
        metadata_bytes = metadata_path.read_bytes()
        changed_metadata = json.loads(metadata_bytes)
        changed_metadata["description"] = "Implement the whole plan"
        metadata_path.write_text(json.dumps(changed_metadata))
        try:
            with self.assertRaises(ValueError):
                schedule.completion_status(Path(contract), workflow.contract(contract))
        finally:
            metadata_path.write_bytes(metadata_bytes)
        status_command = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                          "status", "--contract", contract]
        checked_status = subprocess.run(status_command, cwd=self.project, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, checked_status.returncode, checked_status.stderr)
        self.assertEqual("completed", json.loads(checked_status.stdout)["status"])
        automatic_status = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                            "auto-status", "--bootstrap-dir", json.loads(result.stdout)["bootstrap_dir"],
                            "--repositories", args[args.index("--repositories") + 1],
                            "--read-policy", args[args.index("--read-policy") + 1]]
        checked_auto = subprocess.run(automatic_status, cwd=self.project, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, checked_auto.returncode, checked_auto.stderr)
        self.assertEqual("completed", json.loads(checked_auto.stdout)["status"])
        self.source.write_text("changed after certification\n")
        try:
            stale_status = subprocess.run(status_command, cwd=self.project, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(0, stale_status.returncode)
            stale_auto = subprocess.run(automatic_status, cwd=self.project, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(0, stale_auto.returncode)
        finally:
            self.source.write_text("after\n")
        self.assertEqual(["ac-1"], record["verified_criteria"])
        self.assertEqual(reviewed, archive_review.advance(self.project, contract, "codex", str(self.executable),
                                                          verify_models=False, verify_completion=schedule.completion_status))

    def test_multi_repo_initialization_precedes_implementation_and_refuses_late_capture(self):
        value = {"repos": ["api", "service"], "initialize_all_repos": True}
        api_state = [(1, self.run / "api/state-1.json", {"status": "initialized"})]
        with patch.object(schedule.workflow, "history", side_effect=[api_state, []]), \
             patch.object(schedule.workflow, "validate_history"), \
             patch.object(schedule.setup, "advance", return_value={"status": "initialized"}) as setup_step:
            result = schedule.initialize_missing(self.project, Path(self.contract), value, "codex", str(self.executable), self.now)
        self.assertEqual(("initialized", "service"), (result["status"], result["repo"]))
        self.assertEqual("service", setup_step.call_args.args[2])
        api_state[0][2]["status"] = "ready"
        with patch.object(schedule.workflow, "history", side_effect=[api_state, []]), \
             patch.object(schedule.setup, "advance") as setup_step:
            result = schedule.initialize_missing(self.project, Path(self.contract), value, "codex", str(self.executable), self.now)
        self.assertEqual("blocked", result["status"])
        self.assertIn("after lifecycle work started", result["reason"])
        setup_step.assert_not_called()

    def test_scheduler_blocks_unverified_static_prerequisite(self):
        self.c["preflight_checks"]["api"] = [{"id": "env.exec", "kind": "empirical",
            "argv": [sys.executable, "-c", "print('ready')"], "verification": "runtime works"}]
        self.c["prerequisites"] = [{"id": "prereq.static", "repo": "api", "kind": "static",
            "verification": "inspect configuration", "autonomous_check": True}]
        self.save("contract.json", self.c)
        self.move("initialized")
        self.response.write_text(json.dumps({"checks": [{"id": "prereq.static", "status": "unverified",
            "assertion": "Configuration is safe", "sites": ["source.txt"], "reason": "Source cannot establish this"}]}))
        result, deadline = {"status": "running"}, time.monotonic() + 60
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("blocked", result.get("status"), result)
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertFalse(list((self.run / "operations").glob("auto-preflight-*-gate-task.json")))
        self.assertFalse(list((self.run / "static-checks").rglob("*-evidence.json")))

    def test_static_prerequisite_dispatches_with_only_empirical_preflight_checks(self):
        self.c["preflight_checks"]["api"] = [{"id": "env.exec", "kind": "empirical",
            "argv": [sys.executable, "-c", "print('ready')"], "verification": "runtime works"}]
        self.c["prerequisites"] = [{"id": "prereq.static", "repo": "api", "kind": "static",
            "verification": "inspect source", "autonomous_check": True}]
        self.save("contract.json", self.c)
        self.move("initialized")
        self.response.write_text(json.dumps({"checks": [{"id": "prereq.static", "status": "passed",
            "assertion": "The source contains the prerequisite", "sites": ["source.txt"], "reason": "Inspected source"}]}))
        result, deadline = {"status": "running"}, time.monotonic() + 90
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("ready", result.get("status"), result)
        event = workflow.history(self.run / "api")[-1][2]
        report = json.loads(Path(event["preflight_path"]).read_text())
        record = json.loads(Path(report["prerequisite_evidence_paths"]["prereq.static"]).read_text())
        self.assertEqual(("static", "checker", "passed"), (record["kind"], record["producer"], record["status"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_scheduler_observes_scenario_before_entering_preflight(self):
        self.c["acceptance"]["mode"] = "scenario-probe"
        self.c["acceptance"]["scenario_probes"] = {"api": {
            "argv": [sys.executable, "-c", "import sys; print('original symptom'); sys.exit(2)"],
            "failure": {"exit_code": 2, "stream": "stdout", "contains": "original symptom"}}}
        self.c["preflight_checks"]["api"] = [{"id": "env.runtime", "kind": "empirical",
            "argv": [sys.executable, "-c", "print('environment ready')"], "verification": "environment ready"}]
        self.save("contract.json", self.c)
        self.move("initialized")
        result = self.step()
        self.assertEqual(("running", "scenario-before"), (result["status"], result["stage"]))
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])
        limit = time.monotonic() + 35
        while result.get("status") == "running" and time.monotonic() < limit:
            time.sleep(0.05)
            result = self.step()
        self.assertEqual("ready", result.get("status"), result)
        ready = workflow.history(self.run / "api")[-1][2]
        selection = self.run / "scenario-observations/initial-selection.json"
        self.assertEqual(workflow.sha(selection), ready["artifact_hashes"][str(selection)])
        workflow.validate_history(self.contract, "api")
        resumed = self.step()
        self.assertEqual(("blocked", "ready"), (resumed["status"], resumed["stage"]))
        self.assertIn("operation-bound implementation policy", resumed["reason"])

    def test_scheduler_seals_independent_static_and_empirical_preflight(self):
        marker = self.root / "static-command-must-not-run"
        prereq_marker = self.root / "static-prerequisite-must-not-run"
        store = self.root / "static-preflight-store"
        store.mkdir()
        store_input = store / "config.txt"
        store_input.write_text("configured\n")
        info = store.stat()
        self.c["external_stores"] = {"data": {"path": str(store), "device": info.st_dev, "inode": info.st_ino}}
        self.c["preflight_checks"]["api"][0]["input_paths"] = [str(store_input)]
        self.c["preflight_checks"]["api"][0]["external_input_stores"] = {str(store_input): "data"}
        self.c["preflight_checks"]["api"][0]["argv"] = [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ran')"]
        self.c["preflight_checks"]["api"].append({"id": "env.exec", "kind": "empirical",
            "argv": [sys.executable, "-c", "print('environment ready')"], "verification": "runtime works"})
        self.c["prerequisites"] = [
            {"id": "prereq.static", "repo": "api", "kind": "static", "verification": "inspect configuration",
             "autonomous_check": True, "argv": [sys.executable, "-c", f"open({str(prereq_marker)!r}, 'w').write('ran')"],
             "input_paths": [str(store_input)], "external_input_stores": {str(store_input): "data"}},
            {"id": "prereq.exec", "repo": "api", "kind": "empirical", "verification": "fixture is available",
             "autonomous_check": True, "argv": [sys.executable, "-c", "print('fixture ready')"]}]
        self.save("contract.json", self.c)
        self.move("initialized")
        self.response.write_text(json.dumps({"checks": [{"id": "env.runtime", "status": "passed",
            "assertion": "The source and input have the expected fixtures", "sites": ["source.txt", str(store_input)],
            "reason": "Inspected source and STORE input"}, {"id": "prereq.static", "status": "passed",
            "assertion": "The configuration is present", "sites": [str(store_input)], "reason": "Inspected the input"}]}))
        result = {"status": "running"}
        limit = time.monotonic() + 60
        while result.get("status") == "running" and time.monotonic() < limit:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("ready", result.get("status"), result)
        self.assertFalse(marker.exists())
        self.assertFalse(prereq_marker.exists())
        events = workflow.history(self.run / "api")
        ready = events[-1][2]
        report = json.loads(Path(ready["preflight_path"]).read_text())
        records = [json.loads(Path(path).read_text()) for path in report["evidence_paths"]]
        self.assertEqual({("env.runtime", "checker", "static"), ("env.exec", "orchestrator", "empirical")},
                         {(item["criterion_id"], item["producer"], item["kind"]) for item in records})
        prerequisites = {name: json.loads(Path(path).read_text()) for name, path in report["prerequisite_evidence_paths"].items()}
        self.assertEqual({"prereq.static", "prereq.exec"}, set(prerequisites))
        self.assertEqual(("checker", "static"), (prerequisites["prereq.static"]["producer"], prerequisites["prereq.static"]["kind"]))
        self.assertEqual(("orchestrator", "empirical"), (prerequisites["prereq.exec"]["producer"], prerequisites["prereq.exec"]["kind"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        inspection = Path(prerequisites["prereq.static"]["static_check_inspection_path"])
        original = inspection.read_bytes()
        inspection.write_text('{}')
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        inspection.write_bytes(original)
        with self.assertRaisesRegex(ValueError, "independent of static preflight"):
            workflow.require_independent_author(self.contract, workflow.contract(self.contract), "reviewer-id")

    def test_scheduler_waits_for_final_scenario_before_independent_checker(self):
        value = {"repos": ["api"], "workflow": "fix", "acceptance": {"mode": "scenario-probe",
                 "scenario_probes": {"api": {}}}, "telemetry_policy": {"agent_checker_required": True}}
        events = [(1, self.run / "api/state-1.json", {"status": "gates-passed"})]
        probe = Mock(side_effect=[{"status": "running", "stage": "scenario-after"}, None])
        with patch.object(schedule.workflow, "digest", return_value={"status": "ok", "current_status": "gates-passed"}), \
             patch.object(schedule.workflow, "history", return_value=events), \
             patch.object(schedule.workflow, "validate_history"), \
             patch.object(schedule, "load", return_value=SimpleNamespace(advance_final=probe)), \
             patch.object(schedule.assessment, "advance", return_value={"status": "running", "phase_id": "checker"}) as checker:
            first = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable), self.now)
            self.assertEqual("scenario-after", first["stage"])
            checker.assert_not_called()
            second = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable), self.now)
            self.assertEqual("checker", second["phase_id"])
            checker.assert_called_once()

    def test_scheduler_advances_next_explicitly_independent_repository(self):
        value = {"repos": ["api", "service"], "independent_repos": True}
        last = {"status": "verified", "scope": ["source.txt"], "source_scope": ["source.txt"],
                "source_manifest": "manifest", "excludes": []}
        events = [(1, self.run / "api/state-1.json", last)]
        digests = [{"status": "ok", "current_status": "verified"},
                   {"status": "ok", "current_status": "uninitialized"}]
        with patch.object(schedule.workflow, "digest", side_effect=digests), \
             patch.object(schedule.workflow, "history", side_effect=[events, []]), \
             patch.object(schedule.workflow, "validate_history"), \
             patch.object(schedule.workflow, "fresh"), \
             patch.object(schedule.setup, "advance", return_value={"status": "initialized"}) as setup_step:
            result = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable), self.now)
        self.assertEqual(("initialized", "service"), (result["status"], result["repo"]))
        self.assertEqual("service", setup_step.call_args.args[2])

    def test_scheduler_still_blocks_unresolved_cross_repository_sync(self):
        value = {"repos": ["api", "service"]}
        last = {"status": "verified", "scope": [], "source_scope": [], "source_manifest": "manifest"}
        with patch.object(schedule.workflow, "digest", side_effect=[{"status": "ok", "current_status": "verified"},
                                                                    {"status": "ok", "current_status": "uninitialized"}]), \
             patch.object(schedule.workflow, "history", side_effect=[[(1, self.run / "api/state-1.json", last)], []]), \
             patch.object(schedule.workflow, "validate_history"), patch.object(schedule.workflow, "fresh"):
            result = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable), self.now)
        self.assertEqual("blocked", result["status"])
        self.assertIn("build and sync", result["reason"])

    def test_handoff_scheduler_requires_bound_supported_dependencies(self):
        value = {"repo_handoffs": [{"producer": "api", "consumer": "service"}], "initialize_all_repos": True,
                 "telemetry_policy": {"agent_handoff_binding_required": True, "agent_implementation_required": True,
                                      "agent_checker_required": True},
                 "criteria": [{"id": "ac-1", "repos": ["api"]}, {"id": "ac-2", "repos": ["service"]}]}
        self.assertTrue(schedule.supported_handoffs(value))
        for field, unsupported in (("cross_repo_contracts", [{"id": "cross"}]),
                                   ("external_stores", [{"id": "store"}]),
                                   ("slice_schedules", {"service": "plan"}), ("from_review", True)):
            self.assertFalse(schedule.supported_handoffs({**value, field: unsupported}), field)
        self.assertFalse(schedule.supported_handoffs({**value, "criteria": [{"repos": ["api", "service"]}]}))
        self.assertFalse(schedule.supported_handoffs({**value, "telemetry_policy": {}}))

    def test_running_consumer_does_not_recapture_its_original_source(self):
        value = {"repos": ["api", "service"], "repo_handoffs": [{"producer": "api", "consumer": "service"}],
                 "initialize_all_repos": True, "criteria": [], "telemetry_policy": {
                     "agent_handoff_binding_required": True, "agent_implementation_required": True,
                     "agent_checker_required": True}}
        producer = {"status": "verified", "scope": [], "source_scope": [], "source_manifest": "manifest"}
        consumer = {"status": "ready"}
        digests = [{"status": "ok", "current_status": "verified"}, {"status": "ok", "current_status": "ready"}]
        histories = [[(1, self.run / "api/state-1.json", producer)], [(1, self.run / "service/state-1.json", consumer)]]
        with patch.object(schedule.workflow, "digest", side_effect=digests), \
             patch.object(schedule.workflow, "history", side_effect=histories), \
             patch.object(schedule.workflow, "validate_history"), patch.object(schedule.workflow, "fresh"), \
             patch.object(schedule.workflow, "guarded_sha", return_value="a" * 64), \
             patch.object(schedule.runtime, "guard"), patch.object(schedule.review.phase, "artifact_exists", return_value=True), \
             patch.object(schedule.workflow.repo_handoffs, "observe_producers"), \
             patch.object(schedule.workflow.repo_handoffs, "validate_capture") as validate, \
             patch.object(schedule.workflow.repo_handoffs, "capture") as capture, \
             patch.object(schedule.implementation, "advance", return_value={"status": "running"}):
            result = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable), self.now)
        self.assertEqual("running", result["status"])
        validate.assert_called_once()
        capture.assert_not_called()

    def test_scheduler_preflights_consumer_after_verified_producer_but_does_not_sync(self):
        value = {"repos": ["api", "service"], "repo_handoffs": [{"producer": "api", "consumer": "service"}],
                 "initialize_all_repos": True, "criteria": [], "telemetry_policy": {
                     "agent_handoff_binding_required": True, "agent_implementation_required": True,
                     "agent_checker_required": True}}
        last = {"status": "verified", "scope": [], "source_scope": [], "source_manifest": "manifest"}
        consumer = {"status": "initialized"}
        digests = [{"status": "ok", "current_status": "verified"},
                   {"status": "ok", "current_status": "initialized"}]
        with patch.object(schedule.workflow, "digest", side_effect=digests), \
             patch.object(schedule.workflow, "history", side_effect=[[(1, self.run / "api/state-1.json", last)],
                                                         [(1, self.run / "service/state-1.json", consumer)]]), \
             patch.object(schedule.workflow, "validate_history"), patch.object(schedule.workflow, "fresh"), \
             patch.object(schedule.workflow.repo_handoffs, "observe_producers", return_value=[{"producer": "api"}]), \
             patch.object(schedule.gates, "advance", return_value={"status": "ready"}) as preflight:
            result = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable), self.now)
        self.assertEqual(("ready", "service"), (result["status"], result["repo"]))
        self.assertEqual("preflight", preflight.call_args.kwargs["kind"])

    def test_scheduler_refuses_stale_verified_repository_before_advancing(self):
        value = {"repos": ["api", "service"], "independent_repos": True}
        last = {"status": "verified", "scope": ["source.txt"], "source_scope": [], "source_manifest": "manifest"}
        with patch.object(schedule.workflow, "digest", return_value={"status": "ok", "current_status": "verified"}), \
             patch.object(schedule.workflow, "history", return_value=[(1, self.run / "api/state-1.json", last)]), \
             patch.object(schedule.workflow, "validate_history"), \
             patch.object(schedule.workflow, "fresh", side_effect=ValueError("Source is stale")), \
             patch.object(schedule.setup, "advance") as setup_step:
            with self.assertRaisesRegex(ValueError, "Source is stale"):
                schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable), self.now)
        setup_step.assert_not_called()

    def test_planner_rejoins_one_read_only_operation_and_binds_its_result(self):
        repositories = [{"id": "api", "path": str(self.repo)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        context = planner.context_module.build(self.project, "fix", "Fix original scenario", repositories, policy)
        proposal = context["proposal_skeleton"]
        counter = self.project / "planner-counter"
        self.response.write_text(json.dumps(proposal))
        self.executable.write_text('#!' + sys.executable + '\nimport json,pathlib,sys,time\nsys.stdin.read()\n'
            'p=pathlib.Path(' + repr(str(counter)) + '); p.write_text(p.read_text()+"x" if p.exists() else "x")\n'
            'time.sleep(.2)\nanswer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
            'for e in [{"type":"thread.started","thread_id":"planner-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed"}]: print(json.dumps(e))\n')
        args = (self.project, context, "codex", str(self.executable))
        role = self.project / ".codex/agents/plan-checker.toml"
        expected_role = role.read_text()
        role.write_text('name = "plan-checker"\ndeveloper_instructions = "Outdated"\n')
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            result = planner.advance(*args)
            if result["status"] != "running":
                break
            time.sleep(.05)
        self.assertEqual("proposed", result["status"], result)
        self.assertEqual(expected_role, role.read_text())
        self.assertEqual(("planner-id", proposal), (result["session_id"], result["proposal"]))
        self.assertEqual(proposal, json.loads(Path(result["proposal_path"]).read_text()))
        self.assertEqual(result, planner.advance(*args))
        self.assertEqual("x", counter.read_text())
        self.assertFalse((self.project / "plans/.fix-runs").exists())
        cli = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "propose",
               "--workflow", "fix", "--request", "Fix original scenario", "--repositories", json.dumps(repositories),
               "--read-policy", json.dumps(policy), "--host", "codex", "--executable", str(self.executable)]
        observed = subprocess.run(cli, cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, observed.returncode, observed.stderr)
        self.assertEqual(result, json.loads(observed.stdout))
        self.assertEqual("x", counter.read_text())

    def test_planner_bounds_technical_retries_and_preserves_attempts(self):
        repositories = [{"id": "api", "path": str(self.repo)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        context = planner.context_module.build(self.project, "fix", "Fix original scenario", repositories, policy)
        counter = self.project / "planner-counter"
        self.executable.write_text('#!' + sys.executable + '\nimport pathlib,sys\nsys.stdin.read()\n'
            'p=pathlib.Path(' + repr(str(counter)) + '); p.write_text(p.read_text()+"x" if p.exists() else "x")\n'
            'sys.exit(1)\n')
        args = (self.project, context, "codex", str(self.executable))
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            result = planner.advance(*args)
            if result["status"] != "running":
                break
            time.sleep(.05)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Planner technical retry limit reached", result["reason"])
        self.assertEqual("Planner process failed", result["last_failure"])
        self.assertEqual(result, planner.advance(*args))
        self.assertEqual("xxxx", counter.read_text())

    def test_planner_bounds_worker_failures_before_intent(self):
        repositories = [{"id": "api", "path": str(self.repo)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        context = planner.context_module.build(self.project, "fix", "Fix original scenario", repositories, policy)
        args = (self.project, context, "codex", str(self.executable))

        def failed_worker(directory, identifier, *args, **kwargs):
            (directory / (identifier + "-worker-stderr")).write_text("failed to acquire lock")
            return None

        with patch.object(planner.journal, "start_worker", side_effect=failed_worker) as launch:
            for _ in range(5):
                result = planner.advance(*args)
                if result["status"] == "blocked":
                    break
        self.assertEqual("blocked", result["status"])
        self.assertIn("before recording", result["last_failure"])
        self.assertEqual(4, launch.call_count)

    def test_planner_refuses_changed_plan_before_dispatch(self):
        repositories = [{"id": "api", "path": str(self.repo)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        plan = self.project / "plan.md"
        plan.write_text("Approved behavior\n")
        context = planner.context_module.build(self.project, "ship", "Implement plan", repositories, policy,
                                               plan_path=str(plan))
        plan.write_text("Different behavior\n")
        with self.assertRaisesRegex(ValueError, "no longer matches"):
            planner.advance(self.project, context, "codex", str(self.executable))
        self.assertFalse((self.project / "plans/.proposal-operations").exists())

    def test_planner_retries_technical_failure_but_not_explicit_blocker(self):
        repositories = [{"id": "api", "path": str(self.repo)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        context = planner.context_module.build(self.project, "fix", "Fix original scenario", repositories, policy)
        counter = self.project / "planner-counter"
        self.executable.write_text('#!' + sys.executable + '\nimport json,pathlib,sys\nsys.stdin.read()\n'
            'p=pathlib.Path(' + repr(str(counter)) + '); p.write_text(p.read_text()+"x" if p.exists() else "x")\n'
            'if len(p.read_text()) == 1: sys.exit(1)\n'
            'answer=json.dumps({"status":"blocked","reason":"Missing environment"})\n'
            'for e in [{"type":"thread.started","thread_id":"planner-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed"}]: print(json.dumps(e))\n')
        args = (self.project, context, "codex", str(self.executable))
        limit = time.monotonic() + 40
        while time.monotonic() < limit:
            result = planner.advance(*args)
            if result["status"] != "running":
                break
            time.sleep(.05)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Missing environment", result["reason"])
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual(result, planner.advance(*args))
        self.assertEqual("xx", counter.read_text())

    def test_planner_retries_malformed_agent_output_and_keeps_original_attempt(self):
        repositories = [{"id": "api", "path": str(self.repo)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        context = planner.context_module.build(self.project, "fix", "Fix original scenario", repositories, policy)
        counter = self.project / "planner-counter"
        proposal = context["proposal_skeleton"]
        self.executable.write_text('#!' + sys.executable + '\nimport json,pathlib,sys\nsys.stdin.read()\n'
            'p=pathlib.Path(' + repr(str(counter)) + '); p.write_text(p.read_text()+"x" if p.exists() else "x")\n'
            'answer="not json" if len(p.read_text()) == 1 else ' + repr(json.dumps(proposal)) + '\n'
            'for e in [{"type":"thread.started","thread_id":"planner-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed"}]: print(json.dumps(e))\n')
        args = (self.project, context, "codex", str(self.executable))
        limit = time.monotonic() + 40
        while time.monotonic() < limit:
            result = planner.advance(*args)
            if result["status"] != "running":
                break
            time.sleep(.05)
        self.assertEqual("proposed", result["status"], result)
        self.assertEqual(1, result["technical_retries_used"])
        self.assertEqual("xx", counter.read_text())
        self.assertTrue((Path(result["operation_dir"]) / "proposal-result.json").exists())
        self.assertTrue((Path(result["operation_dir"]) / "proposal-retry-1-result.json").exists())

    def test_auto_step_prepares_planner_result_and_starts_controller(self):
        original = "Fix original scenario"
        run = self.project / "plans/.fix-runs/automatic"
        check = lambda name: {"id": name, "kind": "empirical", "verification": "command passes",
                              "argv": [sys.executable, "-I", "-B", "-c", "print('ok')"]}
        proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(original.encode()).hexdigest(),
            "contract": {"criteria": [{"id": "fix.ac-1", "mandatory": True, "repos": ["api"], "kind": "static",
                "requirement": "correct behavior", "source": "user request", "verification": "inspect source",
                "environment": "fixture", "data_scope": "null"}],
                "required_gates": {"api": [check("gate.tests")]}, "pre_review_checks": {"api": [check("early.tests")]},
                "preflight_checks": {"api": [check("env.tests")]}, "prerequisites": [], "cross_repo_contracts": [],
                "budget_work_items": {"api": "automatic-fix"}, "acceptance": {"original_scenario": "null input",
                "expected_behavior": "correct output", "non_goals": "no unrelated changes", "mode": "improvement",
                "criterion_ids": ["fix.ac-1"]}},
            "scopes": {"api": {"scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []}}}
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nprompt=sys.stdin.read()\n'
            'answer=' + repr(json.dumps(proposal)) + ' if prompt.startswith("RESULT_MODE=proposal") else "{}"\n'
            'for e in [{"type":"thread.started","thread_id":"agent-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed"}]: print(json.dumps(e))\n')
        args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto-step",
                "--workflow", "fix", "--run-dir", str(run), "--request", original,
                "--authorization", "Run autonomously", "--approved-at", (self.now - timedelta(minutes=1)).isoformat(),
                "--repositories", json.dumps([{"id": "api", "path": str(self.repo)}]),
                "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--host", "codex", "--executable", str(self.executable)]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            completed = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=30)
            self.assertEqual(0, completed.returncode, completed.stderr)
            result = json.loads(completed.stdout)
            if result.get("contract_path"):
                break
            self.assertEqual("proposal", result.get("stage"), result)
            time.sleep(.05)
        self.assertEqual(str(run / "contract.json"), result.get("contract_path"), result)
        self.addCleanup(supervisor.stop, result["contract_path"])
        contract = json.loads((run / "contract.json").read_text())
        self.assertEqual("correct behavior", contract["criteria"][0]["requirement"])
        self.assertEqual("Run autonomously", contract["autonomy"]["user_authorization"])

    def test_auto_step_rejects_missing_authorization_before_planner_dispatch(self):
        run = self.project / "plans/.fix-runs/automatic"
        args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto-step",
                "--workflow", "fix", "--run-dir", str(run), "--request", "Fix scenario",
                "--authorization", " ", "--approved-at", (self.now - timedelta(minutes=1)).isoformat(),
                "--repositories", json.dumps([{"id": "api", "path": str(self.repo)}]),
                "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--host", "codex", "--executable", str(self.executable)]
        result = subprocess.run(args, cwd=self.project, capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("authorization", json.loads(result.stderr)["reason"])
        self.assertFalse((self.project / "plans/.proposal-operations").exists())
        self.assertFalse(run.exists())

    def test_auto_detaches_planning_and_starts_controller_after_caller_exits(self):
        original = "Fix original scenario"
        run = self.project / "plans/.fix-runs/detached-auto"
        check = lambda name: {"id": name, "kind": "empirical", "verification": "command passes",
                              "argv": [sys.executable, "-I", "-B", "-c", "print('ok')"]}
        proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(original.encode()).hexdigest(),
            "contract": {"criteria": [{"id": "fix.ac-1", "mandatory": True, "repos": ["api"], "kind": "static",
                "requirement": "correct behavior", "source": "user request", "verification": "inspect source",
                "environment": "fixture", "data_scope": "null"}],
                "required_gates": {"api": [check("gate.tests")]}, "pre_review_checks": {"api": [check("early.tests")]},
                "preflight_checks": {"api": [check("env.tests")]}, "prerequisites": [], "cross_repo_contracts": [],
                "budget_work_items": {"api": "detached-auto-fix"}, "acceptance": {"original_scenario": "null input",
                "expected_behavior": "correct output", "non_goals": "no unrelated changes", "mode": "improvement",
                "criterion_ids": ["fix.ac-1"]}},
            "scopes": {"api": {"scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []}}}
        counter = self.project / "detached-planner-counter"
        invalid_proposal = json.loads(json.dumps(proposal))
        del invalid_proposal["contract"]["criteria"][0]["environment"]
        unsupported_proposal = json.loads(json.dumps(proposal))
        unsupported_proposal["contract"]["preflight_checks"]["api"][0] = {
            "id": "env.tests", "kind": "static", "verification": "inspect runtime"}
        self.executable.write_text('#!' + sys.executable + '\nimport json,pathlib,sys,time\nprompt=sys.stdin.read()\n'
            'if prompt.startswith("RESULT_MODE=proposal"):\n'
            '    p=pathlib.Path(' + repr(str(counter)) + '); p.write_text(p.read_text()+"x" if p.exists() else "x")\n'
            '    if len(p.read_text()) == 1: sys.exit(1)\n'
            'time.sleep(.4)\nanswer=(' + repr(json.dumps(proposal)) + ' if "Autonomous execution cannot run" in prompt else ('
            + repr(json.dumps(unsupported_proposal)) + ' if "VALIDATION_FEEDBACK_JSON:" in prompt else '
            + repr(json.dumps(invalid_proposal)) + ')) if prompt.startswith("RESULT_MODE=proposal") else "{}"\n'
            'for e in [{"type":"thread.started","thread_id":"agent-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed"}]: print(json.dumps(e))\n')
        args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto",
                "--workflow", "fix", "--run-dir", str(run), "--request", original,
                "--authorization", "Run autonomously", "--approved-at", (self.now - timedelta(minutes=1)).isoformat(),
                "--repositories", json.dumps([{"id": "api", "path": str(self.repo)}]),
                "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--host", "codex", "--executable", str(self.executable)]
        starters = [subprocess.Popen(args, cwd=self.project, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    for _ in range(2)]
        starts = []
        for starter in starters:
            stdout, stderr = starter.communicate(timeout=30)
            self.assertEqual(0, starter.returncode, stderr)
            starts.append(json.loads(stdout))
        self.assertTrue(all(item["status"] == "running" for item in starts), starts)
        self.assertEqual(1, len({item["bootstrap_dir"] for item in starts}))
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and not (run / "operations/supervisor-config.json").exists():
            time.sleep(.05)
        self.assertTrue((run / "operations/supervisor-config.json").exists(), "detached bootstrap did not start controller")
        self.addCleanup(supervisor.stop, str(run / "contract.json"))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            again = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=30)
            self.assertEqual(0, again.returncode, again.stderr)
            result = json.loads(again.stdout)
            if result.get("contract_path"):
                break
            time.sleep(.05)
        self.assertEqual(str(run / "contract.json"), result.get("contract_path"), result)
        contract = json.loads((run / "contract.json").read_text())
        self.assertEqual("correct behavior", contract["criteria"][0]["requirement"])
        bootstrap_config = json.loads((Path(starts[0]["bootstrap_dir"]) / "bootstrap-config.json").read_text())
        self.assertEqual(bootstrap_config["bootstrap_deadline_at"], contract["autonomy_deadline_at"])
        scheduler_binding = json.loads((run / "operations/scheduler-start.json").read_text())
        self.assertEqual(bootstrap_config["bootstrap_deadline_at"], scheduler_binding["deadline_at"])
        status_args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto-status",
                       "--bootstrap-dir", starts[0]["bootstrap_dir"], "--repositories", args[args.index("--repositories") + 1],
                       "--read-policy", args[args.index("--read-policy") + 1]]
        status_result = subprocess.run(status_args, cwd=self.project, capture_output=True, text=True, timeout=30)
        self.assertEqual(0, status_result.returncode, status_result.stderr)
        self.assertEqual(str(run / "contract.json"), json.loads(status_result.stdout).get("contract_path"))
        self.assertEqual("xxxx", counter.read_text())
        validations = list((self.project / "plans/.proposal-operations").glob("*/contract-validation.json"))
        self.assertEqual(2, len(validations))
        reasons = [json.loads(path.read_text())["reason"] for path in validations]
        self.assertTrue(any("environment" in reason for reason in reasons))
        self.assertTrue(any("preflight_checks/env.tests" in reason for reason in reasons))

    def test_auto_retries_observed_bootstrap_process_failure_without_resetting_identity(self):
        run = self.project / "plans/.fix-runs/automatic"
        args = (self.project, "fix", run, "Fix original scenario", "Run autonomously",
                (self.now - timedelta(minutes=1)).isoformat(), [{"id": "api", "path": str(self.repo)}],
                {"read_excludes": {}, "inherited_read_policy": None}, "codex", str(self.executable))
        observations = [{"status": "finished", "intent": {}, "result": {"exit_code": -9}},
                        {"status": "absent"}, {"status": "running"}]
        with patch.object(bootstrap.journal, "inspect", side_effect=observations), \
             patch.object(bootstrap.journal, "require_same_request") as check, \
             patch.object(bootstrap.journal, "start_worker", return_value=None) as launch:
            result = bootstrap.advance(*args)
        self.assertEqual("running", result["status"])
        self.assertEqual("bootstrap-2", launch.call_args.args[1])
        self.assertEqual(1, check.call_count)

    def test_auto_refreshes_controller_status_instead_of_reusing_start_response(self):
        run = self.project / "plans/.fix-runs/automatic"
        contract = run / "contract.json"
        recorded = {"status": "running", "contract_path": str(contract), "preparation_status": "prepared"}
        status_calls = []

        class FakeSupervisor:
            @staticmethod
            def status(path):
                self.assertEqual(contract, path)
                status_calls.append(path)
                return {"status": "blocked", "reason": "A real gate failed"}

        with patch.object(bootstrap, "load", return_value=FakeSupervisor) as loader:
            result = bootstrap.controller_result(self.project, "fix", recorded, ())
            again = bootstrap.controller_result(self.project, "fix", recorded, ())
        self.assertEqual("blocked", again["status"])
        loader.assert_called_once_with("autonomous_supervisor")
        self.assertEqual([contract, contract], status_calls)
        self.assertEqual(("blocked", "A real gate failed", str(contract)),
                         (result["status"], result["reason"], result["contract_path"]))
        recorded["contract_path"] = str(self.root / "other/contract.json")
        with self.assertRaisesRegex(ValueError, "invalid controller contract"):
            bootstrap.controller_result(self.project, "fix", recorded, ())

    def test_auto_does_not_report_completion_when_final_evidence_is_stale(self):
        contract = self.project / "plans/.fix-runs/automatic/contract.json"

        class FakeSupervisor:
            @staticmethod
            def status(path):
                return {"status": "completed"}

            class workflow:
                @staticmethod
                def contract(path):
                    return {"schema_version": 2}

            class schedule:
                @staticmethod
                def completion_status(path, value):
                    raise ValueError("Completion source changed after certification")

        with patch.object(bootstrap, "load", return_value=FakeSupervisor):
            with self.assertRaisesRegex(ValueError, "source changed"):
                bootstrap.controller_result(self.project, "fix", {"contract_path": str(contract)}, ())

    def test_auto_bootstrap_deadline_does_not_reset_on_reentry(self):
        run = self.project / "plans/.fix-runs/automatic"
        args = (self.project, "fix", run, "Fix original scenario", "Run autonomously",
                (self.now - timedelta(minutes=1)).isoformat(), [{"id": "api", "path": str(self.repo)}],
                {"read_excludes": {}, "inherited_read_policy": None}, "codex", str(self.executable))

        class FakeClock(datetime):
            current = self.now

            @classmethod
            def now(cls, tz=None):
                return cls.current

        with patch.object(bootstrap, "datetime", FakeClock), \
             patch.object(bootstrap.journal, "start_worker", return_value=None) as launch:
            first = bootstrap.advance(*args)
            self.assertEqual("running", first["status"])
            FakeClock.current = self.now + timedelta(days=2)
            second = bootstrap.advance(*args)
        self.assertEqual("blocked", second["status"])
        self.assertEqual("Autonomous bootstrap deadline reached", second["reason"])
        self.assertEqual(1, launch.call_count)

    def test_auto_changed_plan_does_not_create_new_bootstrap(self):
        run = self.project / "plans/.ship-runs/automatic"
        plan = self.project / "plan.md"
        plan.write_text("Original approved plan\n")
        args = (self.project, "ship", run, "Implement plan", "Run autonomously",
                (self.now - timedelta(minutes=1)).isoformat(), [{"id": "api", "path": str(self.repo)}],
                {"read_excludes": {}, "inherited_read_policy": None}, "codex", str(self.executable))
        with patch.object(bootstrap.journal, "start_worker", return_value=None) as launch:
            first = bootstrap.advance(*args, plan_path=str(plan))
            self.assertEqual("running", first["status"])
            plan.write_text("Changed plan\n")
            with self.assertRaisesRegex(ValueError, "differs from the original input"):
                bootstrap.advance(*args, plan_path=str(plan))
            observed = bootstrap.status(self.project, first["bootstrap_dir"], args[6], args[7])
            self.assertEqual("interrupted", observed["status"])
            (Path(first["bootstrap_dir"]) / "bootstrap-1-worker-stderr").write_text("failed to acquire lock")
            observed = bootstrap.status(self.project, first["bootstrap_dir"], args[6], args[7])
            self.assertEqual("interrupted", observed["status"])
            self.assertIn("before recording", observed["reason"])
            with self.assertRaisesRegex(ValueError, "policy"):
                bootstrap.status(self.project, first["bootstrap_dir"], args[6],
                                 {"read_excludes": {"api": ["private"]}, "inherited_read_policy": None})
        group = self.project / "plans/.bootstrap-operations"
        self.assertEqual(1, len(list(group.iterdir())))
        self.assertEqual(1, launch.call_count)

    def test_auto_rejoins_legacy_bootstrap_identity(self):
        run = self.project / "plans/.fix-runs/automatic"
        repositories = [{"id": "api", "path": str(self.repo)}]
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        request = "Fix original scenario"
        context = bootstrap.planner.context_module.build(self.project, "fix", request, repositories, policy)
        old_identity = bootstrap.state.digest({"project": str(self.project), "context": context})
        old = self.project / "plans/.bootstrap-operations" / old_identity
        old.mkdir(parents=True)
        config = {"schema_version": 1, "project": str(self.project), "workflow": "fix", "run_dir": str(run),
                  "request": request, "authorization": "Run autonomously", "approved_at": self.now.isoformat(),
                  "repositories": repositories, "read_policy": policy, "plan_path": None,
                  "context_sha256": bootstrap.state.digest(context), "host": "codex", "executable": str(self.executable)}
        bootstrap.journal.publish(old / "bootstrap-config.json", config)
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            result = bootstrap.advance(self.project, "fix", run, request, "Run autonomously", self.now.isoformat(),
                                       repositories, policy, "codex", str(self.executable))
        self.assertEqual(str(old), result["bootstrap_dir"])
        self.assertEqual([old], list(old.parent.iterdir()))

    def test_auto_does_not_duplicate_bootstrap_through_repository_or_plan_alias(self):
        run = self.project / "plans/.ship-runs/automatic"
        plan = self.project / "plan.md"
        plan.write_text("Approved plan\n")
        repo_alias = self.project / "repo-alias"
        repo_alias.symlink_to(self.repo, target_is_directory=True)
        plan_alias = self.root / "project-alias"
        plan_alias.symlink_to(self.project, target_is_directory=True)
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        common = (self.project, "ship", run, "Implement plan", "Run autonomously",
                  (self.now - timedelta(minutes=1)).isoformat())
        with patch.object(bootstrap.journal, "start_worker", return_value=None):
            first = bootstrap.advance(*common, [{"id": "api", "path": str(self.repo)}], policy,
                                      "codex", str(self.executable), plan_path=str(plan))
            again = bootstrap.advance(*common, [{"id": "api", "path": str(repo_alias)}], policy,
                                      "codex", str(self.executable), plan_path=str(plan_alias / "plan.md"))
        self.assertEqual(first["bootstrap_dir"], again["bootstrap_dir"])
        self.assertEqual(1, len(list((self.project / "plans/.bootstrap-operations").iterdir())))

    def test_auto_bounds_contract_revisions_without_creating_a_run(self):
        run = self.project / "plans/.fix-runs/invalid-proposal"
        config = {"workflow": "fix", "run_dir": str(run), "request": "Fix scenario", "authorization": "Run",
                  "approved_at": self.now.isoformat(), "repositories": [{"id": "api", "path": str(self.repo)}],
                  "read_policy": {"read_excludes": {}, "inherited_read_policy": None}, "host": "codex",
                  "executable": str(self.executable), "plan_path": None, "project": str(self.project)}
        context = bootstrap.planner.context_module.build(self.project, "fix", config["request"],
                                                          config["repositories"], config["read_policy"])
        config["context_sha256"] = bootstrap.state.digest(context)
        revisions = []
        retry_limits = []

        class InvalidRunner:
            @staticmethod
            def main(argv):
                revision = int(argv[argv.index("--proposal-revision") + 1])
                revisions.append(revision)
                retry_limits.append(int(argv[argv.index("--proposal-retry-limit") + 1]))
                if revision:
                    feedback = json.loads(argv[argv.index("--proposal-feedback") + 1])
                    self.assertEqual("Missing environment", feedback["reason"])
                return {"status": "revise", "stage": "proposal", "reason": "Missing environment",
                        "previous_proposal": {"schema_version": 1}, "validation_path": "/validation",
                        "technical_retries_used": 1 if revision == 0 else 0}

        with patch.object(bootstrap, "load", return_value=InvalidRunner):
            result = bootstrap.worker(config)
        self.assertEqual([0, 1, 2, 3], revisions)
        self.assertEqual([3, 2, 2, 2], retry_limits)
        self.assertEqual("Proposal revision limit reached", result["reason"])
        self.assertFalse(run.exists())

    def bootstrap_recovery_fixture(self):
        run = self.project / "plans/.fix-runs/bootstrap-recovery"
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        repositories = [{"id": "api", "path": str(self.repo)}]
        context = bootstrap.planner.context_module.build(self.project, "fix", "Fix scenario", repositories, policy)
        config = {"schema_version": 1, "workflow": "fix", "run_dir": str(run), "request": "Fix scenario",
                  "authorization": "Run", "approved_at": self.now.isoformat(), "repositories": repositories,
                  "read_policy": policy, "host": "codex", "executable": str(self.executable), "plan_path": None,
                  "project": str(self.project), "context_sha256": bootstrap.state.digest(context)}
        directory = bootstrap.bootstrap_directory(self.project, context, ())
        with bootstrap.state.open_directory(directory, create=True):
            pass
        bootstrap.journal.publish(directory / "bootstrap-config.json", config)
        return run, directory, config

    def test_bootstrap_retries_unexpected_errors_without_fabricating_success(self):
        run, directory, config = self.bootstrap_recovery_fixture()
        calls = []
        class Runner:
            @staticmethod
            def main(_argv):
                calls.append(None)
                if len(calls) <= 2:
                    raise OSError("temporary IO failure")
                return {"status": "blocked", "stage": "proposal", "reason": "missing permission"}
        original_load = bootstrap.load
        def load_module(name, path=None):
            return Runner if name == "runner" else original_load(name, path)
        with patch.object(bootstrap, "load", side_effect=load_module), patch.object(bootstrap.time, "sleep"):
            result = bootstrap.worker(config)
        self.assertEqual("blocked", result["status"])
        self.assertEqual("missing permission", result["reason"])
        self.assertEqual(3, len(calls))
        attempts = sorted((directory / "recovery").glob("*/attempt-*.json"))
        self.assertEqual(2, len(attempts))
        self.assertEqual(workflow.sha(attempts[0]), json.loads(attempts[1].read_text())["previous_sha256"])
        self.assertFalse(run.exists())

    def test_bootstrap_retry_preserves_revision_feedback_and_original_authorization(self):
        run, directory, config = self.bootstrap_recovery_fixture()
        calls = []
        original_proposal = {"schema_version": 1, "slicing": ["api"], "slicing_required": ["api"]}
        class Runner:
            @staticmethod
            def main(argv):
                revision = int(argv[argv.index("--proposal-revision") + 1])
                calls.append(revision)
                if len(calls) == 1:
                    return {"status": "revise", "stage": "proposal", "reason": "invalid schedule",
                            "previous_proposal": original_proposal, "validation_path": "/validation",
                            "technical_retries_used": 0}
                if len(calls) == 2:
                    raise OSError("temporary IO failure")
                feedback = json.loads(argv[argv.index("--proposal-feedback") + 1])
                self.assertEqual(original_proposal, feedback["previous_proposal"])
                self.assertEqual("Run", argv[argv.index("--authorization") + 1])
                return {"status": "blocked", "stage": "proposal", "reason": "test stop"}
        original_load = bootstrap.load
        def load_module(name, path=None):
            return Runner if name == "runner" else original_load(name, path)
        with patch.object(bootstrap, "load", side_effect=load_module), patch.object(bootstrap.time, "sleep"):
            result = bootstrap.worker(config)
        self.assertEqual("blocked", result["status"])
        self.assertEqual([0, 1, 1], calls)
        self.assertEqual(1, len(list((directory / "recovery").glob("*/attempt-*.json"))))
        self.assertFalse(run.exists())

    def test_bootstrap_error_budget_survives_worker_restart(self):
        run, directory, config = self.bootstrap_recovery_fixture()
        calls = []
        class Runner:
            @staticmethod
            def main(_argv):
                calls.append(None)
                raise OSError("persistent error")
        original_load = bootstrap.load
        def load_module(name, path=None):
            return Runner if name == "runner" else original_load(name, path)
        with patch.object(bootstrap, "load", side_effect=load_module), patch.object(bootstrap.time, "sleep"):
            first = bootstrap.worker(config)
            second = bootstrap.worker(config)
        self.assertEqual("blocked", first["status"])
        self.assertEqual("blocked", second["status"])
        self.assertEqual("persistent error", second["reason"])
        self.assertEqual(3, second["bootstrap_retries_used"])
        self.assertEqual(5, len(calls))
        self.assertEqual(5, len(list((directory / "recovery").glob("*/attempt-*.json"))))
        self.assertFalse(run.exists())

    def test_bootstrap_changing_exception_reason_does_not_reset_budget(self):
        run, directory, config = self.bootstrap_recovery_fixture()
        calls = []
        class Runner:
            @staticmethod
            def main(_argv):
                calls.append(None)
                raise OSError("error " + str(len(calls)))
        original_load = bootstrap.load
        def load_module(name, path=None):
            return Runner if name == "runner" else original_load(name, path)
        with patch.object(bootstrap, "load", side_effect=load_module), patch.object(bootstrap.time, "sleep"):
            result = bootstrap.worker(config)
        self.assertEqual("blocked", result["status"])
        self.assertEqual("error 4", result["reason"])
        self.assertEqual(4, len(calls))
        self.assertEqual(4, len(list((directory / "recovery").glob("*/attempt-*.json"))))
        self.assertFalse(run.exists())

    def test_bootstrap_recovery_rejects_rewritten_attempt_history(self):
        run, directory, config = self.bootstrap_recovery_fixture()
        calls = []
        class Runner:
            @staticmethod
            def main(_argv):
                calls.append(None)
                if len(calls) <= 2:
                    raise OSError("temporary IO failure")
                return {"status": "blocked", "stage": "proposal", "reason": "test stop"}
        original_load = bootstrap.load
        def load_module(name, path=None):
            return Runner if name == "runner" else original_load(name, path)
        with patch.object(bootstrap, "load", side_effect=load_module), patch.object(bootstrap.time, "sleep"):
            first = bootstrap.worker(config)
        self.assertEqual("blocked", first["status"])
        attempts = sorted((directory / "recovery").glob("*/attempt-*.json"))
        self.assertEqual(2, len(attempts))
        changed = json.loads(attempts[0].read_text())
        changed["message"] = "rewritten"
        attempts[0].write_text(json.dumps(changed))
        calls.clear()
        with patch.object(bootstrap, "load", side_effect=load_module), patch.object(bootstrap.time, "sleep"):
            result = bootstrap.worker(config)
        self.assertEqual("blocked", result["status"])
        self.assertIn("history changed", result["recovery_error"])
        self.assertEqual(1, len(calls))
        self.assertFalse(run.exists())

    def test_bootstrap_recovery_never_rebases_a_changed_plan(self):
        run = self.project / "plans/.ship-runs/bootstrap-recovery"
        plan = self.project / "approved-plan.md"
        plan.write_text("original plan\n")
        policy = {"read_excludes": {}, "inherited_read_policy": None}
        repositories = [{"id": "api", "path": str(self.repo)}]
        context = bootstrap.planner.context_module.build(self.project, "ship", "Implement plan", repositories, policy,
                                                          plan_path=str(plan))
        config = {"schema_version": 1, "workflow": "ship", "run_dir": str(run), "request": "Implement plan",
                  "authorization": "Run", "approved_at": self.now.isoformat(), "repositories": repositories,
                  "read_policy": policy, "host": "codex", "executable": str(self.executable), "plan_path": str(plan),
                  "project": str(self.project), "context_sha256": bootstrap.state.digest(context)}
        directory = bootstrap.bootstrap_directory(self.project, context, ())
        with bootstrap.state.open_directory(directory, create=True):
            pass
        bootstrap.journal.publish(directory / "bootstrap-config.json", config)
        calls = []
        class Runner:
            @staticmethod
            def main(_argv):
                calls.append(None)
                plan.write_text("changed plan\n")
                return {"status": "running", "stage": "proposal"}
        original_load = bootstrap.load
        def load_module(name, path=None):
            return Runner if name == "runner" else original_load(name, path)
        with patch.object(bootstrap, "load", side_effect=load_module), patch.object(bootstrap.time, "sleep"):
            result = bootstrap.worker(config)
        self.assertEqual("blocked", result["status"], result)
        self.assertIn("input changed", result["reason"])
        self.assertEqual(1, len(calls))
        self.assertEqual("changed plan\n", plan.read_text())
        self.assertFalse(run.exists())

    def test_bootstrap_recovery_does_not_follow_symlinked_history(self):
        run, directory, config = self.bootstrap_recovery_fixture()
        outside = self.root / "outside-bootstrap-recovery"
        outside.mkdir()
        (outside / "user-file").write_text("preserve")
        (directory / "recovery").symlink_to(outside, target_is_directory=True)
        class Runner:
            @staticmethod
            def main(_argv):
                raise OSError("temporary IO failure")
        original_load = bootstrap.load
        def load_module(name, path=None):
            return Runner if name == "runner" else original_load(name, path)
        with patch.object(bootstrap, "load", side_effect=load_module):
            result = bootstrap.worker(config)
        self.assertEqual("blocked", result["status"])
        self.assertIn("recovery_error", result)
        self.assertEqual("preserve", (outside / "user-file").read_text())
        self.assertEqual(["user-file"], [item.name for item in outside.iterdir()])
        self.assertFalse(run.exists())

    def test_bootstrap_recovers_exception_then_runs_real_preparation(self):
        run, directory, config = self.bootstrap_recovery_fixture()
        self.addCleanup(lambda: supervisor.stop(run / "contract.json") if (run / "contract.json").exists() else None)
        check = lambda identifier: {"id": identifier, "kind": "empirical", "verification": "command passes",
                                    "argv": [sys.executable, "-I", "-B", "-c", "print('ok')"]}
        proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(config["request"].encode()).hexdigest(),
            "contract": {"criteria": [{"id": "fix.ac-1", "mandatory": True, "repos": ["api"], "kind": "static",
                "requirement": "correct behavior", "source": "user request", "verification": "inspect source",
                "environment": "fixture", "data_scope": "null"}], "required_gates": {"api": [check("gate.tests")]},
                "pre_review_checks": {"api": [check("early.tests")]}, "preflight_checks": {"api": [check("env.tests")]},
                "prerequisites": [], "cross_repo_contracts": [], "budget_work_items": {"api": "bootstrap-recovery"},
                "acceptance": {"original_scenario": "null input", "expected_behavior": "correct output", "non_goals": "none",
                               "mode": "improvement", "criterion_ids": ["fix.ac-1"]}},
            "scopes": {"api": {"scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []}}}
        self.executable.write_text('#!' + sys.executable + '\nimport json,sys\nprompt=sys.stdin.read()\n'
            'answer=' + repr(json.dumps(proposal)) + ' if prompt.startswith("RESULT_MODE=proposal") else "{}"\n'
            'for e in [{"type":"thread.started","thread_id":"agent-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n')
        original_load = bootstrap.load
        real_runner = original_load("runner", Path(bootstrap.__file__).resolve().parent.parent / "scripts/ship_run.py")
        calls = []
        class Runner:
            @staticmethod
            def main(argv):
                calls.append(None)
                if len(calls) == 1:
                    raise OSError("temporary IO failure")
                return real_runner.main(argv)
        def load_module(name, path=None):
            return Runner if name == "runner" else original_load(name, path)
        old = Path.cwd()
        try:
            os.chdir(self.project)
            with patch.object(bootstrap, "load", side_effect=load_module):
                result = bootstrap.worker(config)
        finally:
            os.chdir(old)
        self.assertIn(result["status"], {"running", "blocked"}, result)
        self.assertEqual(str(run / "contract.json"), result.get("contract_path"))
        self.assertGreater(len(calls), 1)
        self.assertEqual(1, len(list((directory / "recovery").glob("*/attempt-*.json"))))
        self.assertTrue((run / "contract.json").is_file())

    def test_auto_rejects_plan_changed_during_background_preparation(self):
        run = self.project / "plans/.ship-runs/changed-plan"
        plan = self.project / "plan.md"
        plan.write_text("Original plan\n")
        config = {"workflow": "ship", "run_dir": str(run), "request": "Implement plan", "authorization": "Run",
                  "approved_at": self.now.isoformat(), "repositories": [{"id": "api", "path": str(self.repo)}],
                  "read_policy": {"read_excludes": {}, "inherited_read_policy": None}, "host": "codex",
                  "executable": str(self.executable), "plan_path": str(plan), "project": str(self.project)}
        context = bootstrap.planner.context_module.build(self.project, "ship", config["request"],
            config["repositories"], config["read_policy"], plan_path=str(plan))
        config["context_sha256"] = bootstrap.state.digest(context)
        calls = []

        class ChangingRunner:
            @staticmethod
            def main(argv):
                calls.append(argv)
                plan.write_text("Changed plan\n")
                return {"status": "running", "stage": "proposal"}

        with patch.object(bootstrap, "load", return_value=ChangingRunner):
            result = bootstrap.worker(config)
        self.assertEqual("blocked", result["status"])
        self.assertIn("input changed", result["reason"])
        self.assertEqual(1, len(calls))
        self.assertFalse(run.exists())

    def test_worker_deadline_uses_original_sealed_scheduler_binding(self):
        (self.run / "operations").mkdir(exist_ok=True)
        (self.run / "operations/scheduler.lock").touch()
        with self.assertRaisesRegex(ValueError, "deadline binding is missing"):
            schedule.journal.autonomous_deadline(self.contract)
        expected = schedule.binding(Path(self.contract), self.c, self.now)
        self.assertEqual(expected, schedule.journal.autonomous_deadline(self.contract))
        self.meta["started_at"] = (self.now - timedelta(seconds=2)).isoformat()
        self.save("run.json", self.meta)
        with self.assertRaisesRegex(ValueError, "deadline binding changed"):
            schedule.journal.autonomous_deadline(self.contract)

    def test_scheduler_uses_earlier_bootstrap_deadline_without_resetting_it(self):
        absolute = (self.now + timedelta(hours=3)).isoformat()
        self.c["autonomy_deadline_at"] = absolute
        self.save("contract.json", self.c)
        (self.run / "operations").mkdir(exist_ok=True)
        bound = schedule.binding(Path(self.contract), self.c, self.now)
        self.assertEqual(datetime.fromisoformat(absolute), bound)
        self.assertEqual(bound, schedule.journal.autonomous_deadline(self.contract))
        result = self.step(now=self.now + timedelta(hours=4))
        self.assertEqual("Autonomous deadline reached", result["reason"])

    def test_controller_deadline_terminates_inflight_review_operation(self):
        self.c["autonomy"]["deadline_seconds"] = 45
        self.save("contract.json", self.c)
        self.meta["started_at"] = datetime.now(timezone.utc).isoformat()
        self.save("run.json", self.meta)
        self.ready()
        self.implement()
        marker = self.root / "review-started"
        self.executable.write_text('#!' + sys.executable + '\nimport pathlib,sys,time\nsys.stdin.read()\n'
                                   'pathlib.Path(' + repr(str(marker)) + ').touch()\ntime.sleep(120)\n')
        deadline = time.monotonic() + 40
        while not marker.exists() and time.monotonic() < deadline:
            outcome = self.step()
            self.assertNotEqual("blocked", outcome["status"], outcome)
            time.sleep(.05)
        self.assertTrue(marker.exists(), "review did not start before the run deadline")
        process_end = None
        deadline = time.monotonic() + 70
        while time.monotonic() < deadline:
            paths = list((self.run / "operations").glob("auto-review-*-process-end.json"))
            if paths:
                process_end = paths[0]
                break
            time.sleep(.05)
        self.assertIsNotNone(process_end, "review process did not stop at the bound deadline")
        self.assertTrue(json.loads(process_end.read_text())["deadline_expired"])
        identifier = process_end.name.removesuffix("-process-end.json")
        deadline = time.monotonic() + 10
        observed = schedule.journal.inspect(self.run / "operations", identifier)
        while observed["status"] == "running" and time.monotonic() < deadline:
            time.sleep(.05)
            observed = schedule.journal.inspect(self.run / "operations", identifier)
        self.assertEqual("finished", observed["status"], observed)
        self.assertIsNone(observed["result"]["exit_code"])
        self.assertIn("deadline", observed["result"]["error"])

    def test_selects_review_then_gates_from_real_recorded_state(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        role = self.project / ".codex/agents/reviewer.toml"
        expected = role.read_text()
        role.write_text('name = "reviewer"\ndeveloper_instructions = "Outdated"\n')
        deadline = time.monotonic() + 40
        outcome = {}
        while time.monotonic() < deadline:
            outcome = self.step()
            if outcome["status"] == "blocked":
                break
            time.sleep(.02)
        self.assertEqual("blocked", outcome["status"])
        self.assertEqual("gates-passed", outcome["stage"])
        self.assertEqual(expected, role.read_text())
        events = workflow.history(self.run / "api")
        self.assertEqual(["reviewed", "gates-passed"], [event[2]["status"] for event in events[-2:]])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_checks_acceptance_and_completes_verified_fix(self):
        self.c["telemetry_policy"]["agent_checker_required"] = True
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        proof = self.evidence("fix.ac-1")
        checked = {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1", "implementation": "met",
                   "verification": "verified", "reason": "the assertion exercises the original null scenario",
                   "evidence_paths": [proof]}]}
        self.executable.write_text('#!' + sys.executable + '\nimport json,pathlib,sys\nprompt=sys.stdin.read()\n'
            'answer=' + repr(json.dumps(checked)) + ' if prompt.startswith("Bound assessment inputs") else '
            'pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
            'for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n')
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 180
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] in {"blocked", "completed"}:
                break
            time.sleep(.05)
        self.assertEqual("completed", outcome["status"], outcome)
        self.assertTrue(Path(outcome["certificate_path"]).is_file())
        self.assertEqual("verified", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_repairs_plan_gap_and_rechecks_until_completed(self):
        self.c["telemetry_policy"].update(agent_implementation_required=True, agent_checker_required=True,
                                           agent_plan_gap_required=True)
        self.c["author_rotation"] = "capsule"
        self.c["criteria"][0]["kind"] = "static"
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        self.ready()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        gap = {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1", "implementation": "partial",
                "verification": "unverified", "reason": "behavior remains incorrect", "evidence_paths": []}]}
        complete = {"assessment": {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1",
                    "implementation": "met", "verification": "verified", "reason": "inspected corrected source",
                    "evidence_paths": ["evidence:inspection-1"]}]},
                    "static_evidence": [{"id": "inspection-1", "criterion_id": "fix.ac-1",
                        "assertion": "correct behavior is present", "sites": ["source.txt"],
                        "environment": "fixture", "data_scope": "null"}]}
        repair_code = "\n".join(gate_repair_script("plan-gap-id").splitlines()[1:]).replace(
            "prompt = sys.stdin.read()", "prompt = _dispatch_prompt", 1)
        dispatcher = ('\nif prompt.startswith("Bound plan-gap repair inputs"):\n'
                      '    _dispatch_prompt=prompt\n    exec(' + repr(repair_code) + ')\n    sys.exit(0)\n'
                      'if prompt.startswith("Bound assessment inputs"):\n'
                      '    ctx=json.loads(prompt.splitlines()[1])\n'
                      '    fixed=(pathlib.Path(ctx["repo_path"])/"source.txt").read_text()=="fixed\\n"\n'
                      '    answer=json.dumps(' + repr(complete) + ' if fixed else ' + repr(gap) + ')\n'
                      '    for e in [{"type":"thread.started","thread_id":"checker-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n'
                      'if prompt.startswith("Bound review inputs"):\n'
                      '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                      '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatcher))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 480
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] in {"blocked", "completed"}:
                break
            time.sleep(.05)
        self.assertEqual("completed", outcome["status"], outcome)
        events = workflow.history(self.run / "api")
        self.assertEqual(["gates-passed", "edited-unverified", "pre-review-passed", "reviewed", "gates-passed", "verified"],
                         [event[2]["status"] for event in events[-6:]])
        self.assertEqual((1, 0), (events[-1][2]["review_fix_count"], events[-1][2]["gate_fix_count"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_scheduler_seals_static_and_empirical_gates(self):
        marker = self.root / "static-gate-must-not-run"
        store = self.root / "gate-store"
        store.mkdir()
        input_path = store / "config.txt"
        input_path.write_text("configured\n")
        info = store.stat()
        self.c["external_stores"] = {"data": {"path": str(store), "device": info.st_dev, "inode": info.st_ino}}
        self.c["required_gates"]["api"].append({"id": "gate.static", "kind": "static", "verification": "inspect",
            "argv": [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ran')"],
            "input_paths": [str(input_path)], "external_input_stores": {str(input_path): "data"}})
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        deadline = time.monotonic() + 90
        result = {"status": "running"}
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("reviewed", result.get("status"), result)
        self.response.write_text(json.dumps({"checks": [{"id": "gate.static", "status": "passed",
            "assertion": "The source and configuration meet the gate", "sites": ["source.txt", str(input_path)],
            "reason": "Inspected the source and STORE input"}]}))
        deadline = time.monotonic() + 90
        result = {"status": "running"}
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("gates-passed", result.get("status"), result)
        self.assertFalse(marker.exists())
        event = workflow.history(self.run / "api")[-1][2]
        records = [json.loads(Path(path).read_text()) for path in event["gate_evidence_paths"]]
        self.assertEqual({("gate.static", "checker", "static"), ("gate.tests", "orchestrator", "empirical")},
                         {(item["criterion_id"], item["producer"], item["kind"]) for item in records})
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.assertFalse(workflow.stale_binding(workflow.contract(self.contract), "api", event))
        input_path.write_text("changed\n")
        self.assertTrue(workflow.stale_binding(workflow.contract(self.contract), "api", event))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_static_gate_binds_the_reviewed_deliverable(self):
        self.c["deliverables"] = {"api": [{"id": "result", "path": str(self.source),
            "criterion_ids": ["fix.ac-1"], "required_at": {"scope": "repo"}}]}
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-c", "print('checked')"]
        self.c["required_gates"]["api"] = [{"id": "gate.static", "kind": "static", "verification": "inspect"}]
        self.save("contract.json", self.c)
        self.ready()
        self.source.write_text("after\n")
        matrix = self.save("matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "correct output",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        self.move("implemented", matrix_path=matrix, original_agent_id="original-1")
        result, deadline = {"status": "running"}, time.monotonic() + 90
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("pre-review-passed", result.get("status"), result)
        body = json.loads(Path(self.review()).read_text())
        delivered = workflow.history(self.run / "api")[-1][2]["deliverable_manifest_path"]
        body["deliverable_binding"] = {"path": delivered, "sha256": workflow.sha(delivered)}
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        result, deadline = {"status": "running"}, time.monotonic() + 90
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("reviewed", result.get("status"), result)
        reviewed = workflow.history(self.run / "api")[-1][2]
        self.response.write_text(json.dumps({"checks": [{"id": "gate.static", "status": "passed",
            "assertion": "The source has the expected structure", "sites": ["source.txt"], "reason": "Inspected source"}]}))
        result, deadline = {"status": "running"}, time.monotonic() + 90
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("gates-passed", result.get("status"), result)
        event = workflow.history(self.run / "api")[-1][2]
        records = [json.loads(Path(path).read_text()) for path in event["gate_evidence_paths"]]
        for record in records:
            self.assertEqual(reviewed["deliverable_manifest_path"], record["deliverable_binding"]["path"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_empirical_gate_cannot_invalidate_static_gate_and_pass(self):
        store = self.root / "changing-gate-store"
        store.mkdir()
        input_path = store / "config.txt"
        input_path.write_text("configured\n")
        info = store.stat()
        self.c["external_stores"] = {"data": {"path": str(store), "device": info.st_dev, "inode": info.st_ino}}
        self.c["required_gates"]["api"][0]["argv"] = [sys.executable, "-c",
            f"from pathlib import Path; Path({str(input_path)!r}).write_text('changed')"]
        self.c["required_gates"]["api"].append({"id": "gate.static", "kind": "static", "verification": "inspect",
            "input_paths": [str(input_path)], "external_input_stores": {str(input_path): "data"}})
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        result, deadline = {"status": "running"}, time.monotonic() + 90
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("reviewed", result.get("status"), result)
        self.response.write_text(json.dumps({"checks": [{"id": "gate.static", "status": "passed",
            "assertion": "The configuration is present", "sites": [str(input_path)], "reason": "Inspected input"}]}))
        result, deadline = {"status": "running"}, time.monotonic() + 90
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("blocked", result.get("status"), result)
        self.assertEqual("blocked", result.get("phase_status"), result)
        self.assertEqual("unverified", result["gate_results"]["gate.static"]["status"])
        self.assertEqual("reviewed", workflow.history(self.run / "api")[-1][2]["status"])

    def test_scheduler_seals_static_and_empirical_pre_review(self):
        marker = self.root / "static-pre-review-must-not-run"
        store = self.root / "pre-review-store"
        store.mkdir()
        store_input = store / "settings.txt"
        store_input.write_text("settings\n")
        info = store.stat()
        self.c["external_stores"] = {"data": {"path": str(store), "device": info.st_dev, "inode": info.st_ino}}
        self.c["deliverables"] = {"api": [{"id": "result", "path": str(self.source),
            "criterion_ids": ["fix.ac-1"], "required_at": {"scope": "repo"}}]}
        static = self.c["pre_review_checks"]["api"][0]
        static.update(kind="static", argv=[sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ran')"])
        static.pop("command", None)
        static["input_paths"] = [str(store_input)]
        static["external_input_stores"] = {str(store_input): "data"}
        self.c["pre_review_checks"]["api"].append({"id": "early.exec", "kind": "empirical",
            "argv": [sys.executable, "-c", "print('checked')"], "verification": "run check"})
        self.save("contract.json", self.c)
        self.ready()
        self.source.write_text("after\n")
        matrix = self.save("matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "correct output",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        self.move("implemented", matrix_path=matrix, original_agent_id="original-1")
        self.response.write_text(json.dumps({"checks": [{"id": "early.tests", "status": "passed",
            "assertion": "The corrected source has the expected structure", "sites": ["source.txt", str(store_input)],
            "reason": "Inspected source and STORE input"}]}))
        result = {"status": "running"}
        deadline = time.monotonic() + 90
        while result.get("status") in {"running", "uncertain"} and time.monotonic() < deadline:
            result = self.step()
            time.sleep(.05)
        self.assertEqual("pre-review-passed", result.get("status"), result)
        self.assertFalse(marker.exists())
        event = workflow.history(self.run / "api")[-1][2]
        records = [json.loads(Path(path).read_text()) for path in event["pre_review_evidence_paths"]]
        self.assertEqual({("early.tests", "checker", "static"), ("early.exec", "orchestrator", "empirical")},
                         {(item["criterion_id"], item["producer"], item["kind"]) for item in records})
        for record in records:
            self.assertEqual(event["deliverable_manifest_path"], record["deliverable_binding"]["path"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        inspection = Path(next(item for item in records if item["kind"] == "static")["static_check_inspection_path"])
        original = inspection.read_bytes()
        inspection.write_text('{}')
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        inspection.write_bytes(original)
        with self.assertRaisesRegex(ValueError, "independent of static"):
            workflow.require_independent_author(self.contract, workflow.contract(self.contract), "reviewer-id")
        self.assertFalse(workflow.stale_binding(workflow.contract(self.contract), "api", event))
        store_input.write_text("changed settings\n")
        self.assertTrue(workflow.stale_binding(workflow.contract(self.contract), "api", event))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_drives_implemented_source_through_pre_review_and_gates(self):
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        self.ready()
        self.source.write_text("after\n")
        matrix = self.save("matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "correct output",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        self.move("implemented", matrix_path=matrix, original_agent_id="original-1")
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 180
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("blocked", outcome["status"], outcome)
        self.assertEqual("gates-passed", outcome["stage"])
        events = workflow.history(self.run / "api")
        self.assertEqual(["implemented", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in events[-4:]])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_launch_cli_prepares_and_completes_proposed_fix(self):
        original = "Fix the original observable behavior"
        run = self.project / "plans/.fix-runs/from-proposal"
        command = [sys.executable, "-I", "-B", "-c", "print('check passed')"]
        check = lambda identifier: {"id": identifier, "kind": "empirical", "argv": command, "verification": "command passes"}
        proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(original.encode()).hexdigest(),
            "contract": {"criteria": [{"id": "fix.ac-1", "mandatory": True, "repos": ["api"], "kind": "static",
                "requirement": "correct behavior", "source": "user request", "verification": "inspect source",
                "environment": "fixture", "data_scope": "null"}], "required_gates": {"api": [check("gate.tests")]},
                "pre_review_checks": {"api": [check("early.tests")]}, "preflight_checks": {"api": [check("env.tests")]},
                "prerequisites": [], "cross_repo_contracts": [], "budget_work_items": {"api": "proposal-fix"},
                "acceptance": {"original_scenario": "null input", "expected_behavior": "correct output",
                               "non_goals": "no unrelated changes", "mode": "improvement", "criterion_ids": ["fix.ac-1"]}},
            "scopes": {"api": {"scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []}}}
        proposal_path = self.project / "proposal.json"
        proposal_path.write_text(json.dumps(proposal))
        runner = ".agents/workflows/ship-fix/scripts/ship_run.py"
        launch_args = [sys.executable, "-I", "-B", runner, "launch", "--workflow", "fix", "--run-dir", str(run),
            "--proposal", str(proposal_path), "--request", original, "--authorization", "Run the approved scope autonomously",
            "--approved-at", (self.now - timedelta(minutes=1)).isoformat(),
            "--repositories", json.dumps([{"id": "api", "path": str(self.repo)}]),
            "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
            "--host", "codex", "--executable", str(self.executable)]
        body = json.loads(Path(self.review()).read_text())
        body["coverage"]["mandatory_passes"] = [{"id": identifier, "status": "inspected", "reason": "checked",
                                                 "sites": ["source.txt"]} for identifier in ("logic", "security", "coverage")]
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        checked = {"assessment": {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1",
                   "implementation": "met", "verification": "verified", "reason": "inspected source",
                   "evidence_paths": ["evidence:inspection-1"]}]},
                   "static_evidence": [{"id": "inspection-1", "criterion_id": "fix.ac-1",
                       "assertion": "correct behavior is present", "sites": ["source.txt"],
                       "environment": "fixture", "data_scope": "null"}]}
        dispatcher = ('\nif prompt.startswith("Bound assessment inputs"):\n'
                      '    answer=json.dumps(' + repr(checked) + ')\n'
                      '    for e in [{"type":"thread.started","thread_id":"checker-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n'
                      'if prompt.startswith("Bound review inputs"):\n'
                      '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                      '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatcher))
        processes = [subprocess.Popen(launch_args, cwd=self.project, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                     for _ in range(2)]
        launched = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=120)
            self.assertEqual(0, process.returncode, stderr)
            launched.append(json.loads(stdout))
        self.assertTrue(all(item["status"] == "running" for item in launched), launched)
        self.assertEqual(1, len({item["contract_path"] for item in launched}))
        contract = launched[0]["contract_path"]
        self.addCleanup(supervisor.stop, contract)
        alternate = list(launch_args)
        alternate[alternate.index(str(self.executable))] = str(self.project / "missing-unused-host")
        duplicate = run.parent / "same-work-other-run"
        alternate[alternate.index(str(run))] = str(duplicate)
        joined = subprocess.run(alternate, cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, joined.returncode, joined.stderr)
        self.assertEqual(contract, json.loads(joined.stdout)["contract_path"])
        self.assertEqual("existing-run", json.loads(joined.stdout)["preparation_status"])
        self.assertFalse(duplicate.exists())
        deadline = time.monotonic() + 480
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(contract)
            if outcome["status"] in {"blocked", "completed"}:
                break
            time.sleep(.05)
        self.assertEqual("completed", outcome["status"], outcome)
        self.assertEqual("valid", workflow.validate_history(contract, "api")["status"])

    def test_auto_completes_verified_fix_after_adopting_an_edit(self):
        self.test_auto_completes_verified_fix_after_revising_invalid_proposal(adopt=True)

    def test_auto_completes_verified_fix_after_scope_reconciliation(self):
        self.test_auto_completes_verified_fix_after_revising_invalid_proposal(reconcile=True)

    def test_auto_completes_with_an_unscoped_fifo(self):
        os.mkfifo(self.repo / "runtime.fifo")
        self.test_auto_completes_verified_fix_after_revising_invalid_proposal()

    def test_auto_completes_with_legacy_shell_gate(self):
        source = HERE.parents[2]
        shutil.rmtree(self.project / ".agents")
        shutil.rmtree(self.project / ".codex")
        (self.project / ".agents").mkdir()
        installed = subprocess.run([str(source / "install/install.sh"), "HEAD", "--dev", "--host", "codex"],
                                   cwd=self.project, env={**os.environ, "SHIP_SRC": str(source)},
                                   capture_output=True, text=True, timeout=60)
        self.assertEqual(0, installed.returncode, installed.stderr)
        self.assertFalse((self.project / ".agents/workflows/ship-fix").is_symlink())
        self.legacy_shell_gate = True
        self.autonomous_prerequisite = True
        self.test_auto_completes_verified_fix_after_revising_invalid_proposal()

    def test_installed_auto_certifies_original_scenario_with_static_checks_and_prerequisites(self):
        self.scenario_probe = True
        self.test_auto_completes_with_legacy_shell_gate()

    def test_installed_auto_blocks_scenario_launch_error_without_claiming_reproduction(self):
        self.scenario_probe = True
        self.scenario_unavailable = "launch"
        self.test_auto_completes_with_legacy_shell_gate()

    def test_installed_auto_blocks_unavailable_scenario_environment(self):
        self.scenario_probe = True
        self.scenario_unavailable = "environment"
        self.test_auto_completes_with_legacy_shell_gate()

    def test_installed_auto_recovers_interrupted_scenario_without_reexecution(self):
        self.scenario_probe = True
        self.scenario_interruption = True
        self.test_auto_completes_with_legacy_shell_gate()

    def test_auto_completes_verified_fix_after_revising_invalid_proposal(self, adopt=False, reconcile=False):
        original = "Fix the original observable behavior"
        run = self.project / "plans/.fix-runs/from-automatic-input"
        shared_input = self.project / "shared-input.txt"
        shared_input.write_text("original dependency\n")
        command = [sys.executable, "-I", "-B", "-c", getattr(self, "automatic_check_code", "print('check passed')")]
        check = lambda identifier: {"id": identifier, "kind": "empirical", "argv": command,
                                    "verification": "command passes"}
        proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(original.encode()).hexdigest(),
            "contract": {"criteria": [{"id": "fix.ac-1", "mandatory": True, "repos": ["api"], "kind": "static",
                "requirement": "correct behavior", "source": "user request", "verification": "inspect source",
                "environment": "fixture", "data_scope": "null"}], "required_gates": {"api": [check("gate.tests")]},
                "pre_review_checks": {"api": [check("early.tests")]}, "preflight_checks": {"api": [check("env.tests")]},
                "prerequisites": [], "cross_repo_contracts": [], "budget_work_items": {"api": "automatic-verified-fix"},
                "acceptance": {"original_scenario": "null input", "expected_behavior": "correct output",
                               "non_goals": "no unrelated changes", "mode": "improvement", "criterion_ids": ["fix.ac-1"]}},
            "scopes": {"api": {"scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []}}}
        proposal["contract"]["required_gates"]["api"][0]["input_paths"] = [str(shared_input)]
        if getattr(self, "legacy_shell_gate", False):
            gate = proposal["contract"]["required_gates"]["api"][0]
            del gate["argv"]
            gate["command"] = "printf 'shell gate\\n' | cat"
        if getattr(self, "autonomous_prerequisite", False):
            proposal["contract"]["prerequisites"] = [{"id": "prereq.ready", "repo": "api",
                "kind": "empirical", "verification": "required environment is available",
                "autonomous_check": True, "argv": [sys.executable, "-c", "print('ready')"]}]
        if getattr(self, "scenario_probe", False):
            proposal["contract"]["criteria"][0]["kind"] = "empirical"
            probe = ("from pathlib import Path; import sys; before=Path('source.txt').read_text().startswith('before'); "
                     "print('original symptom' if before else 'corrected behavior'); sys.exit(2 if before else 0)")
            if getattr(self, "scenario_interruption", False):
                started_marker, release_marker = self.project / "scenario-started", self.project / "scenario-release"
                self.addCleanup(release_marker.touch)
                probe = ("from pathlib import Path\nimport sys,time\n"
                    "before=Path('source.txt').read_text().startswith('before')\n"
                    "if before:\n Path(" + repr(str(started_marker)) + ").touch()\n"
                    " while not Path(" + repr(str(release_marker)) + ").exists(): time.sleep(.05)\n"
                    "print('original symptom' if before else 'corrected behavior')\n"
                    "sys.exit(2 if before else 0)\n")
            proposal["contract"]["acceptance"].update(mode="scenario-probe", scenario_probes={"api": {
                "argv": [sys.executable, "-c", probe], "failure": {"exit_code": 2, "stream": "stdout",
                "contains": "original symptom"}, "success": {"stream": "stdout", "contains": "corrected behavior"},
                "input_paths": [str(shared_input)]}})
            if getattr(self, "scenario_unavailable", None) == "launch":
                proposal["contract"]["acceptance"]["scenario_probes"]["api"]["argv"] = [str(self.project / "missing-probe")]
            elif getattr(self, "scenario_unavailable", None) == "environment":
                proposal["contract"]["acceptance"]["scenario_probes"]["api"]["argv"] = [sys.executable, "-c",
                    "import sys; print('fixture unavailable'); sys.exit(3)"]
            for group, identifier in (("preflight_checks", "env.static"), ("pre_review_checks", "early.static"),
                                      ("required_gates", "gate.static")):
                proposal["contract"][group]["api"].append({"id": identifier, "kind": "static", "verification": "inspect source"})
            proposal["contract"]["prerequisites"].append({"id": "prereq.static", "repo": "api", "kind": "static",
                "verification": "inspect source", "autonomous_check": True})
        proposal["contract"]["deliverables"] = {"api": [{"id": "result", "path": str(self.source.resolve()),
            "criterion_ids": ["fix.ac-1"], "required_at": {"scope": "repo"}}]}
        invalid = json.loads(json.dumps(proposal))
        del invalid["contract"]["criteria"][0]["environment"]
        body = json.loads(Path(self.review()).read_text())
        body["coverage"]["mandatory_passes"] = [{"id": name, "status": "inspected", "reason": "checked",
                                                   "sites": ["source.txt"]} for name in ("logic", "security", "coverage")]
        if adopt or (reconcile and reconcile not in {"technical", "interrupted"}):
            body["coverage"]["read"].append("new-file.txt")
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        checked = {"assessment": {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1",
                    "implementation": "met", "verification": "verified", "reason": "inspected source",
                    "evidence_paths": ["evidence:inspection-1"]}]},
                   "static_evidence": [{"id": "inspection-1", "criterion_id": "fix.ac-1",
                       "assertion": "correct behavior is present", "sites": ["source.txt"],
                       "environment": "fixture", "data_scope": "null"}]}
        dispatch = ('\nif prompt.startswith("RESULT_MODE=proposal"):\n'
                    '    answer=' + repr(json.dumps(proposal)) + ' if "VALIDATION_FEEDBACK_JSON:" in prompt else '
                    + repr(json.dumps(invalid)) + '\n'
                    '    role="planner-id"\n'
                    'elif prompt.startswith("Bound assessment inputs"):\n'
                    '    answer=json.dumps(' + repr(checked) + ')\n    role="checker-id"\n'
                    'elif prompt.startswith("Bound review inputs"):\n'
                    '    import hashlib\n    ctx=json.loads(prompt.splitlines()[1])\n'
                    '    state=json.loads(pathlib.Path(ctx["state_path"]).read_text())\n'
                    '    manifest=state["deliverable_manifest_path"]\n'
                    '    review=json.loads(pathlib.Path(' + repr(str(self.response)) + ').read_text())\n'
                    '    review["review"]["deliverable_binding"]={"path":manifest,"sha256":hashlib.sha256(pathlib.Path(manifest).read_bytes()).hexdigest()}\n'
                    '    answer=json.dumps(review)\n    role="reviewer-id"\n'
                    'else:\n    role=None\n'
                    'if role:\n'
                    '    for e in [{"type":"thread.started","thread_id":role},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                    '    sys.exit(0)\n')
        if getattr(self, "scenario_probe", False):
            static_dispatch = ('elif prompt.startswith("Bound static inspection inputs"):\n'
                '    ctx=json.JSONDecoder().raw_decode(prompt.split("Inputs (JSON):\\n",1)[1])[0]\n'
                '    answer=json.dumps({"checks":[{"id":c["id"],"status":"passed",'
                '"assertion":"captured source inspected","sites":["source.txt"],"reason":"inspected source"}'
                ' for c in ctx["checks"]]})\n    role="inspector-"+ctx["stage"]\n')
            dispatch = dispatch.replace('elif prompt.startswith("Bound assessment inputs"):\n',
                                        static_dispatch + 'elif prompt.startswith("Bound assessment inputs"):\n')
            dispatch = dispatch.replace('    answer=json.dumps(' + repr(checked) + ')\n    role="checker-id"\n',
                '    ctx=json.JSONDecoder().raw_decode(prompt.split("Inputs (JSON):\\n",1)[1])[0]\n'
                '    evidence=ctx["SCENARIO_EVIDENCE_PATHS"]["fix.ac-1"]\n'
                '    answer=json.dumps({"requirements_match":True,"criteria":[{"criterion_id":"fix.ac-1",'
                '"implementation":"met","verification":"verified","reason":"scenario passed",'
                '"evidence_paths":[evidence]}]})\n    role="checker-id"\n')
        writer = author_script()
        if getattr(self, "overwrite_protected", False):
            marker = self.root / "protected-author-executions"
            injection = ('execution_marker=pathlib.Path(' + repr(str(marker)) + ')\n'
                         'execution_count=int(execution_marker.read_text()) if execution_marker.exists() else 0\n'
                         'execution_marker.write_text(str(execution_count+1))\n'
                         '(pathlib.Path(task["repo_path"]) / "generated.log").write_text("overwritten\\n")\n')
            writer = writer.replace('call("begin-edit", "source.txt")\n', injection + 'call("begin-edit", "source.txt")\n', 1)
        if adopt:
            injection = ('(pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("new content\\n")\n'
                         'try:\n call("scope-check")\n'
                         'except subprocess.CalledProcessError:\n call("adopt-edit", "new-file.txt")\n')
            writer = writer.replace('call("begin-edit", "source.txt")\n',
                                    injection + 'call("begin-edit", "source.txt")\n', 1)
        if reconcile == "mixed":
            marker = getattr(self, "author_marker_dir", self.project) / "first-author-attempt"
            injection = ('marker=pathlib.Path(' + repr(str(marker)) + ')\n'
                         'attempt_count=int(marker.read_text())+1 if marker.exists() else 1\n'
                         'marker.write_text(str(attempt_count))\n'
                         'if attempt_count==1:\n'
                         ' call("begin-edit", "source.txt")\n'
                         ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                         ' for e in [{"type":"thread.started","thread_id":"writer-id"},'
                         '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                         '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                         ' sys.exit(0)\n'
                         'if attempt_count==2:\n'
                         ' (pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("new content\\n")\n'
                         'else:\n call("adopt-edit", "new-file.txt")\n')
            writer = writer.replace('call("begin-edit", "source.txt")\n',
                                    injection + 'call("begin-edit", "source.txt")\n', 1)
            writer = writer.replace('call("scope-check")\n', 'if attempt_count>=3: call("scope-check")\n')
        elif reconcile in {"technical", "interrupted"}:
            marker = getattr(self, "author_marker_dir", self.project) / "first-author-attempt"
            answer = ('json.dumps({"status":"interrupted","reason":"fixture interruption"})'
                      if reconcile == "interrupted" else '"not json"')
            injection = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                         ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                         ' call("begin-edit", "source.txt")\n'
                         ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                         ' for e in [{"type":"thread.started","thread_id":"writer-id"},'
                         '{"type":"item.completed","item":{"type":"agent_message","text":' + answer + '}},'
                         '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                         ' sys.exit(0)\n')
            writer = writer.replace('call("begin-edit", "source.txt")\n',
                                    injection + 'call("begin-edit", "source.txt")\n', 1)
        elif reconcile:
            marker = getattr(self, "author_marker_dir", self.project) / "first-author-attempt"
            injection = ('first_attempt = not pathlib.Path(' + repr(str(marker)) + ').exists()\n'
                         'if first_attempt:\n'
                         ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                         + (' (pathlib.Path(task["repo_path"]) / "new-file.txt").unlink()\n' if reconcile == "deleted" else
                            ' (pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("new content\\n")\n') +
                         'else:\n call("adopt-edit", "new-file.txt")\n')
            writer = writer.replace('call("begin-edit", "source.txt")\n',
                                    injection + 'call("begin-edit", "source.txt")\n', 1)
            writer = writer.replace('call("scope-check")\n', 'if not first_attempt: call("scope-check")\n')
        self.executable.write_text(writer.replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatch))
        args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto",
                "--workflow", "fix", "--run-dir", str(run), "--request", original,
                "--authorization", "Run the approved scope autonomously",
                "--approved-at", (self.now - timedelta(minutes=1)).isoformat(),
                "--repositories", json.dumps([{"id": "api", "path": str(self.repo)}]),
                "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--host", "codex", "--executable", str(self.executable)]
        started = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=30)
        self.assertEqual(0, started.returncode, started.stderr)
        self.assertEqual("running", json.loads(started.stdout)["status"])
        contract = str(run / "contract.json")
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline and not (run / "operations/supervisor-config.json").exists():
            time.sleep(.05)
        self.assertTrue((run / "operations/supervisor-config.json").exists(), "controller was not started")
        self.addCleanup(supervisor.stop, contract)
        if getattr(self, "scenario_interruption", False):
            limit = time.monotonic() + 180
            while time.monotonic() < limit and not started_marker.exists():
                time.sleep(.1)
            self.assertTrue(started_marker.exists(), "Scenario probe did not start")
            process_files = list((run / "operations").glob("auto-scenario-*-process.json"))
            self.assertEqual(1, len(process_files))
            group = json.loads(process_files[0].read_text())["group"]
            parent = subprocess.run(["ps", "-o", "ppid=", "-p", str(group)], capture_output=True, text=True, check=True)
            worker_pid = int(parent.stdout.strip())
            command = subprocess.run(["ps", "-o", "command=", "-p", str(worker_pid)], capture_output=True, text=True, check=True)
            self.assertIn(str(self.project / ".agents/workflows/ship-fix/lib/operation_journal.py"), command.stdout)
            os.kill(worker_pid, signal.SIGKILL)
            release_marker.touch()
        deadline = time.monotonic() + (1200 if getattr(self, "scenario_probe", False) else 480)
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(contract)
            if outcome["status"] in {"blocked", "completed"}:
                break
            time.sleep(.5 if getattr(self, "scenario_probe", False) else .05)
        if getattr(self, "overwrite_protected", False):
            self.assertEqual("blocked", outcome["status"], outcome)
            return
        if getattr(self, "scenario_unavailable", None):
            self.assertEqual(("blocked", "scenario-before"), (outcome.get("status"), outcome.get("stage")), outcome)
            expected = "unavailable" if self.scenario_unavailable == "launch" else "unexpected-failure"
            self.assertEqual(expected, outcome.get("scenario_observation"))
            observations = list((run / "scenario-observations/api").glob("*/observation.json"))
            self.assertEqual(1, len(observations))
            observation = json.loads(observations[0].read_text())
            self.assertEqual(expected, observation["status"])
            if self.scenario_unavailable == "launch":
                self.assertIsNone(observation["exit_code"])
                self.assertTrue(observation["launch_error"])
            else:
                self.assertEqual(3, observation["exit_code"])
                self.assertIsNone(observation["launch_error"])
            self.assertEqual("before\n", self.source.read_text())
            self.assertFalse((run / "completion.json").exists())
            self.assertFalse((run / "scenario-observations/initial-selection.json").exists())
            self.assertFalse(list((run / "operations").glob("auto-implement-*-task.json")))
            for _ in range(2):
                observed = subprocess.run([sys.executable, "-I", "-B",
                    ".agents/workflows/ship-fix/scripts/ship_run.py", "status", "--contract", contract],
                    cwd=self.project, capture_output=True, text=True, timeout=60)
                self.assertEqual(0, observed.returncode, observed.stderr)
                status = json.loads(observed.stdout)
                self.assertEqual(("blocked", expected), (status["status"], status.get("scenario_observation")))
            return
        self.assertEqual("completed", outcome["status"], outcome)
        self.assertEqual("after\n", self.source.read_text())
        if reconcile == "deleted":
            self.assertFalse((self.repo / "new-file.txt").exists())
        elif adopt or (reconcile and reconcile not in {"technical", "interrupted"}):
            self.assertEqual("new content\n", (self.repo / "new-file.txt").read_text())
        if reconcile:
            decisions = list((run / "api/author").glob("*/retry-decision.json"))
            failures = {json.loads(decision.read_text())["failure"] for decision in decisions}
            expected = ({"invalid-handoff", "scope-reconciliation"} if reconcile == "mixed" else
                        {"author-interrupted" if reconcile == "interrupted" else
                         "invalid-handoff" if reconcile == "technical" else "scope-reconciliation"})
            self.assertEqual(expected, failures)
        self.assertEqual("verified", workflow.history(run / "api")[-1][2]["status"])
        self.assertEqual("valid", workflow.validate_history(contract, "api")["status"])
        if getattr(self, "legacy_shell_gate", False):
            self.assertTrue((run / "completion.json").is_file())
            evidence = list((run / "gates/api").glob("*/gate.tests-record.json"))
            self.assertEqual(1, len(evidence))
            self.assertEqual("printf 'shell gate\\n' | cat", json.loads(evidence[0].read_text())["command"])
            for _ in range(2):
                observed = subprocess.run([sys.executable, "-I", "-B",
                    ".agents/workflows/ship-fix/scripts/ship_run.py", "status", "--contract", contract],
                    cwd=self.project, capture_output=True, text=True, timeout=60)
                self.assertEqual(0, observed.returncode, observed.stderr)
                self.assertEqual("completed", json.loads(observed.stdout)["status"])
        if getattr(self, "autonomous_prerequisite", False):
            ready = workflow.history(run / "api")[1][2]
            report = json.loads(Path(ready["preflight_path"]).read_text())
            proof = json.loads(Path(report["prerequisite_evidence_paths"]["prereq.ready"]).read_text())
            self.assertEqual(("passed", 0), (proof["status"], proof["exit_code"]))
        if getattr(self, "scenario_probe", False):
            initial = json.loads((run / "scenario-observations/initial-selection.json").read_text())
            original_observation = json.loads(Path(initial["observations"]["api"]["observation_path"]).read_text())
            final_paths = list((run / "scenario-observations/api").glob("*/final-selection.json"))
            self.assertEqual(1, len(final_paths))
            final = json.loads(final_paths[0].read_text())
            corrected = json.loads(Path(final["observation_path"]).read_text())
            self.assertEqual(("reproduced", "observed-success"), (original_observation["status"], corrected["status"]))
            self.assertEqual(original_observation["probe_sha256"], corrected["probe_sha256"])
            if getattr(self, "scenario_interruption", False):
                original_id = initial["observations"]["api"]["phase_id"]
                self.assertIn(str(run / "operations" / (original_id + "-process-end.json")), initial["artifact_hashes"])
                self.assertNotIn(str(run / "operations" / (original_id + "-result.json")), initial["artifact_hashes"])
                self.assertEqual(2, len(list((run / "scenario-observations/api").glob("*/observation.json"))))
            self.assertEqual("checker", json.loads(Path(report["prerequisite_evidence_paths"]["prereq.static"]).read_text())["producer"])
        validations = list((self.project / "plans/.proposal-operations").glob("*/contract-validation.json"))
        self.assertEqual(1, len(validations))
        again = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, again.returncode, again.stderr)
        self.assertEqual("completed", json.loads(again.stdout)["status"])
        shared_input.write_text("changed dependency\n")
        if getattr(self, "scenario_probe", False):
            stale_status = subprocess.run([sys.executable, "-I", "-B",
                ".agents/workflows/ship-fix/scripts/ship_run.py", "status", "--contract", contract],
                cwd=self.project, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(0, stale_status.returncode)
        stale = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(0, stale.returncode)
        reason = json.loads(stale.stderr)["reason"].lower()
        self.assertTrue("input" in reason or (self.repo == self.project and "source states differ" in reason), reason)

    def test_auto_completes_two_explicitly_independent_repositories(self):
        original = "Fix both independent repositories"
        run = self.project / "plans/.fix-runs/independent"
        second = self.root / "service"
        second.mkdir()
        (second / "source.txt").write_text("before\n")
        repos = ["api", "service"]
        check = lambda identifier: {"id": identifier, "kind": "empirical", "verification": "command passes",
                                    "argv": [sys.executable, "-I", "-B", "-c", "print('passed')"]}
        criteria = [{"id": "fix.ac-" + str(index), "mandatory": True, "repos": [repo], "kind": "static",
                     "requirement": "correct behavior", "source": "user request", "verification": "inspect source",
                     "environment": "fixture", "data_scope": "null"} for index, repo in enumerate(repos, 1)]
        proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(original.encode()).hexdigest(),
            "contract": {"independent_repos": True, "criteria": criteria,
                "required_gates": {repo: [check("gate.tests")] for repo in repos},
                "pre_review_checks": {repo: [check("early.tests")] for repo in repos},
                "preflight_checks": {repo: [check("env.tests")] for repo in repos},
                "prerequisites": [], "cross_repo_contracts": [],
                "budget_work_items": {repo: "independent-" + repo for repo in repos},
                "acceptance": {"original_scenario": "null input", "expected_behavior": "correct output",
                               "non_goals": "no unrelated changes", "mode": "improvement",
                               "criterion_ids": [item["id"] for item in criteria]}},
            "scopes": {repo: {"scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []} for repo in repos}}
        body = json.loads(Path(self.review()).read_text())
        body["coverage"]["mandatory_passes"] = [{"id": name, "status": "inspected", "reason": "checked",
                                                   "sites": ["source.txt"]} for name in ("logic", "security", "coverage")]
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        dispatch = ('\nif prompt.startswith("RESULT_MODE=proposal"):\n'
                    '    answer=' + repr(json.dumps(proposal)) + '\n    role="planner-id"\n'
                    'elif prompt.startswith("Bound assessment inputs"):\n'
                    '    ctx=json.loads(prompt.splitlines()[1]); cid="fix.ac-1" if ctx["repo"]=="api" else "fix.ac-2"\n'
                    '    answer=json.dumps({"assessment":{"requirements_match":True,"criteria":['
                    '{"criterion_id":cid,"implementation":"met","verification":"verified",'
                    '"reason":"inspected source","evidence_paths":["evidence:inspection-1"]}]},'
                    '"static_evidence":[{"id":"inspection-1","criterion_id":cid,"assertion":"correct behavior",'
                    '"sites":["source.txt"],"environment":"fixture","data_scope":"null"}]})\n'
                    '    role="checker-id"\n'
                    'elif prompt.startswith("Bound review inputs"):\n'
                    '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n    role="reviewer-id"\n'
                    'else:\n    role=None\n'
                    'if role:\n'
                    '    for e in [{"type":"thread.started","thread_id":role},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                    '    sys.exit(0)\n')
        writer = author_script().replace('"criterion_id":"fix.ac-1"',
            '"criterion_id":("fix.ac-1" if task["repo"] == "api" else "fix.ac-2")')
        self.executable.write_text(writer.replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatch))
        args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto",
                "--workflow", "fix", "--run-dir", str(run), "--request", original,
                "--authorization", "Run the approved scope autonomously",
                "--approved-at", (self.now - timedelta(minutes=1)).isoformat(),
                "--repositories", json.dumps([{"id": "api", "path": str(self.repo)},
                                              {"id": "service", "path": str(second)}]),
                "--read-policy", json.dumps({"read_excludes": {}, "inherited_read_policy": None}),
                "--host", "codex", "--executable", str(self.executable)]
        started = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=30)
        self.assertEqual(0, started.returncode, started.stderr)
        self.assertEqual("running", json.loads(started.stdout)["status"])
        contract = str(run / "contract.json")
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline and not (run / "operations/supervisor-config.json").exists():
            time.sleep(.05)
        self.assertTrue((run / "operations/supervisor-config.json").exists(), "controller was not started")
        self.addCleanup(supervisor.stop, contract)
        deadline = time.monotonic() + 600
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(contract)
            if outcome["status"] in {"blocked", "completed"}:
                break
            time.sleep(.05)
        self.assertEqual("completed", outcome["status"], outcome)
        for repo, source in (("api", self.source), ("service", second / "source.txt")):
            self.assertEqual("after\n", source.read_text())
            self.assertEqual("verified", workflow.history(run / repo)[-1][2]["status"])
            self.assertEqual("valid", workflow.validate_history(contract, repo)["status"])
        service_initial = workflow.history(run / "service")[0][2]
        starts = [json.loads(path.read_text()) for path in (run / "telemetry").glob("auto-implement-*-start.json")]
        api_start = next(item for item in starts if item.get("repo") == "api")
        self.assertLessEqual(workflow.timestamp(service_initial["at"]), workflow.timestamp(api_start["at"]))

    def test_auto_verifies_a_cross_repository_criterion(self):
        self.test_auto_completes_consumer_handoff(cross=True)

    def test_auto_verifies_empirical_cross_repository_criterion(self):
        self.test_auto_completes_consumer_handoff(cross=True, cross_empirical=True)

    def test_cross_repository_evidence_cannot_substitute_an_equivalent_manifest(self):
        self.test_auto_completes_consumer_handoff(cross=True, cross_empirical=True, wrong_dependency=True)

    def test_cross_repository_checker_rejects_producer_change_during_assessment(self):
        self.test_auto_completes_consumer_handoff(cross=True, drift=True)

    def test_cross_repository_checker_receives_producer_read_exclusions(self):
        (self.repo / "private").mkdir()
        (self.repo / "private/secret.txt").write_text("excluded")
        self.test_auto_completes_consumer_handoff(cross=True, excluded=True)

    def test_handoff_with_producer_read_exclusions(self):
        (self.repo / "private").mkdir()
        (self.repo / "private/secret.txt").write_text("excluded")
        self.test_auto_completes_consumer_handoff(excluded=True)

    def test_auto_completes_consumer_handoff(self, cross=False, drift=False, excluded=False, cross_empirical=False, wrong_dependency=False):
        original = "Update producer and synchronize consumer"
        run = self.project / "plans/.fix-runs/handoff"
        consumer = self.root / "service"
        consumer.mkdir()
        (consumer / "source.txt").write_text("before\n")
        if hasattr(self, "prepare_handoff_consumer"):
            self.prepare_handoff_consumer(consumer)
        repos = ["api", "service"]
        producer_file, consumer_file = self.source.resolve(), (consumer / "source.txt").resolve()
        check = lambda identifier: {"id": identifier, "kind": "empirical", "verification": "command passes",
                                    "argv": [sys.executable, "-I", "-B", "-c", "print('passed')"]}
        criteria = [{"id": "fix.ac-1", "mandatory": True, "repos": ["api"], "kind": "static",
                     "requirement": "producer result", "source": "request", "verification": "inspect source",
                     "environment": "fixture", "data_scope": "null"},
                    {"id": "fix.ac-2", "mandatory": True, "repos": ["service"], "kind": "empirical",
                     "requirement": "consumer synchronization", "source": "request", "verification": "compare artifacts",
                     "environment": "fixture", "data_scope": "null"}]
        if cross:
            criteria.append({"id": "fix.cross", "mandatory": True, "repos": ["api", "service"],
                "assessment_repo": "service", "kind": "empirical" if cross_empirical else "static", "requirement": "producer and consumer agree",
                "source": "request", "verification": "inspect both sources", "environment": "fixture", "data_scope": "null"})
        comparison = "import pathlib,sys; assert pathlib.Path(sys.argv[1]).read_bytes() == pathlib.Path(sys.argv[2]).read_bytes()"
        consumer_gate = {**check("gate.sync"), "argv": [sys.executable, "-I", "-B", "-c", comparison,
                         str(producer_file), str(consumer_file)], "input_paths": [str(producer_file), str(consumer_file)]}
        proposal = {"schema_version": 1, "source_sha256": hashlib.sha256(original.encode()).hexdigest(),
            "contract": {"criteria": criteria, "required_gates": {"api": [check("gate.build")], "service": [consumer_gate]},
                "pre_review_checks": {repo: [check("early.tests")] for repo in repos},
                "preflight_checks": {repo: [check("env.tests")] for repo in repos},
                "prerequisites": [], "cross_repo_contracts": [],
                "budget_work_items": {repo: "handoff-" + repo for repo in repos},
                "deliverables": {"api": [{"id": "package", "path": str(producer_file),
                                           "criterion_ids": ["fix.ac-1"], "required_at": {"scope": "repo"}}]},
                "repo_handoffs": [{"producer": "api", "consumer": "service", "deliverable_id": "package",
                    "producer_gate_id": "gate.build", "consumer_gate_id": "gate.sync",
                    "consumer_criterion_id": "fix.ac-2", "consumer_paths": ["source.txt"]}],
                "acceptance": {"original_scenario": "null input", "expected_behavior": "correct output",
                               "non_goals": "no unrelated changes", "mode": "improvement",
                               "criterion_ids": ["fix.ac-1", "fix.ac-2"]}},
            "scopes": {repo: {"scope": ["source.txt"], "source_scope": ["source.txt"], "excludes": []} for repo in repos}}
        if cross:
            proposal["contract"]["cross_repo_contracts"] = [{"criterion_id": "fix.cross"}]
        source = self.project / "handoff-proposal.json"
        source.write_text(json.dumps(proposal))
        body = json.loads(Path(self.review()).read_text())
        body["coverage"]["mandatory_passes"] = [{"id": name, "status": "inspected", "reason": "checked",
                                                   "sites": ["source.txt"]} for name in ("logic", "security", "coverage")]
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        checked = {"assessment": {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1",
                    "implementation": "met", "verification": "verified", "reason": "inspected source",
                    "evidence_paths": ["evidence:inspection-1"]}]},
                   "static_evidence": [{"id": "inspection-1", "criterion_id": "fix.ac-1", "assertion": "correct source",
                       "sites": ["source.txt"], "environment": "fixture", "data_scope": "null"}]}
        consumer_checked = {"assessment": {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-2",
            "implementation": "met", "verification": "verified", "reason": "compared synchronized files",
            "evidence_paths": [str(run / "consumer-acceptance.json")]}]}, "static_evidence": []}
        if cross:
            consumer_checked["assessment"]["criteria"].append({"criterion_id": "fix.cross", "implementation": "met",
                "verification": "verified", "reason": "checked both sources", "evidence_paths":
                [str(run / "cross-acceptance.json") if cross_empirical else "evidence:cross-1"]})
            if not cross_empirical:
                consumer_checked["static_evidence"].append({"id": "cross-1", "criterion_id": "fix.cross",
                    "assertion": "sources agree", "sites": ["source.txt"], "environment": "fixture", "data_scope": "null"})
        dispatch = ('\nif prompt.startswith("RESULT_MODE=proposal"):\n'
                    '    answer=' + repr(json.dumps(proposal)) + '\n    role="planner-id"\n'
                    'elif prompt.startswith("Bound assessment inputs"):\n'
                    '    ctx=json.loads(prompt.splitlines()[1])\n'
                    '    if ctx["repo"] == "service":\n'
                    '        import hashlib,subprocess\n'
                    + (('        phase_path=next(line.split("=",1)[1] for line in prompt.splitlines() '
                        'if line.startswith("CROSS_REPO_CHECKER_PHASE_START="))\n'
                        '        phase=json.loads(pathlib.Path(phase_path).read_text())\n'
                        '        deps=phase["cross_repo_observation"]["dependencies"]\n'
                        '        assert len(deps)==1 and deps[0]["repo"]=="api"\n'
                        '        read_policy=json.loads(next(line.split("=",1)[1] for line in prompt.splitlines() '
                        'if line.startswith("CROSS_REPO_READ_POLICY_JSON=")))\n'
                        '        assert read_policy==' + repr({"api": ["private"] if excluded else []}) + '\n'
                        '        assert pathlib.Path(' + repr(str(producer_file)) + ').read_text()=="after\\n"\n'
                        + (('        import time\n        pathlib.Path(' + repr(str(run / "checker-waiting")) + ').touch()\n'
                            '        while not pathlib.Path(' + repr(str(run / "checker-release")) + ').exists(): time.sleep(.02)\n') if drift else '')) if cross else '') +
                    '        result=subprocess.run(' + repr(consumer_gate["argv"]) + ',capture_output=True,text=True,check=True)\n'
                    '        log=pathlib.Path(' + repr(str(run / "consumer-acceptance.log")) + '); log.write_text(result.stdout+result.stderr)\n'
                    '        manifest=ctx["source_manifest"]; digest=lambda p: hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()\n'
                    '        evidence={"schema_version":2,"run_id":' + repr(run.name) + ',"repo":"service","criterion_id":"fix.ac-2",'
                    '"claims":[{"id":"fix.ac-2","assertion":"synchronized outputs match"}],"kind":"empirical",'
                    '"producer":"orchestrator","status":"passed","command":"compare artifacts","assertion":"outputs match",'
                    '"scenario":"null input","exit_code":result.returncode,"environment":"fixture","data_scope":"null",'
                    '"before_manifest":manifest,"after_manifest":manifest,"artifact_paths":[str(log)],'
                    '"artifact_hashes":{manifest:digest(manifest),str(log):digest(log)}}\n'
                    '        pathlib.Path(' + repr(str(run / "consumer-acceptance.json")) + ').write_text(json.dumps(evidence))\n'
                    + (('        producer_manifest=deps[0]["source_manifest"]\n'
                        + (('        forged=pathlib.Path(' + repr(str(run / "forged-producer.json")) + ')\n'
                            '        forged.write_bytes(pathlib.Path(producer_manifest).read_bytes())\n'
                            '        producer_manifest=str(forged)\n') if wrong_dependency else '') +
                        '        cross_log=pathlib.Path(' + repr(str(run / "cross-acceptance.log")) + '); cross_log.write_text(result.stdout+result.stderr)\n'
                        '        cross_evidence={"schema_version":2,"run_id":' + repr(run.name) + ',"repo":"service","criterion_id":"fix.cross",'
                        '"claims":[{"id":"fix.cross","assertion":"sources match"}],"kind":"empirical",'
                        '"producer":"orchestrator","status":"passed","command":"compare artifacts","assertion":"sources match",'
                        '"exit_code":result.returncode,"environment":"fixture","data_scope":"null",'
                        '"before_manifest":manifest,"after_manifest":manifest,"dependency_manifests":{"api":producer_manifest},'
                        '"artifact_paths":[str(cross_log),producer_manifest],'
                        '"artifact_hashes":{manifest:digest(manifest),str(cross_log):digest(cross_log),producer_manifest:digest(producer_manifest)}}\n'
                        '        pathlib.Path(' + repr(str(run / "cross-acceptance.json")) + ').write_text(json.dumps(cross_evidence))\n') if cross_empirical else '') +
                    '    answer=json.dumps(' + repr(checked) + ' if ctx["repo"] == "api" else ' + repr(consumer_checked) + ')\n    role="checker-id"\n'
                    'elif prompt.startswith("Bound review inputs"):\n'
                    '    import hashlib\n    ctx=json.loads(prompt.splitlines()[1])\n'
                    '    state=json.loads(pathlib.Path(ctx["state_path"]).read_text()); manifest=state.get("deliverable_manifest_path")\n'
                    '    review=json.loads(pathlib.Path(' + repr(str(self.response)) + ').read_text())\n'
                    '    review["review"]["repo"]=ctx["repo"]; review["review"]["source_fingerprint"]=state["source_fingerprint"]\n'
                    + ('    if ctx["repo"]=="service": review["review"]["coverage"]["read"].append("new-file.txt")\n'
                       if getattr(self, "handoff_scope_retry", False) else '') +
                    '    if manifest: review["review"]["deliverable_binding"]={"path":manifest,"sha256":hashlib.sha256(pathlib.Path(manifest).read_bytes()).hexdigest()}\n'
                    '    answer=json.dumps(review)\n    role="reviewer-id"\n'
                    'else:\n    role=None\n'
                    'if role:\n'
                    '    for e in [{"type":"thread.started","thread_id":role},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                    '    sys.exit(0)\n')
        writer = author_script().replace('"criterion_id":"fix.ac-1"',
            '"criterion_id":("fix.ac-1" if task["repo"] == "api" else "fix.ac-2")')
        if getattr(self, "handoff_scope_retry", False):
            marker = self.root / "consumer-first-author-attempt"
            injection = ('first_consumer_attempt=False\n'
                         'if task["repo"]=="service":\n'
                         ' first_consumer_attempt=not pathlib.Path(' + repr(str(marker)) + ').exists()\n'
                         ' if first_consumer_attempt:\n'
                         '  pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                         '  (pathlib.Path(task["repo_path"])/"new-file.txt").write_text("new content\\n")\n'
                         ' else: call("adopt-edit", "new-file.txt")\n')
            writer = writer.replace('call("begin-edit", "source.txt")\n',
                                    injection + 'call("begin-edit", "source.txt")\n', 1)
            writer = writer.replace('call("scope-check")\n', 'if not first_consumer_attempt: call("scope-check")\n')
        if cross:
            writer = writer.replace('matrix = call("matrix", str(rows))',
                'if task["repo"] == "service":\n'
                ' data=json.loads(rows.read_text())\n'
                ' data.append({"criterion_id":"fix.cross","implementation":"source.txt",'
                '"assertion":"both agree","status":"unverified","reason":"independent acceptance pending","runs":[]})\n'
                ' rows.write_text(json.dumps(data))\n'
                'matrix = call("matrix", str(rows))')
        self.executable.write_text(writer.replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatch))
        args = [sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py", "auto",
                "--workflow", "fix", "--run-dir", str(run), "--request", original,
                "--authorization", "Run autonomously", "--approved-at", (self.now - timedelta(minutes=1)).isoformat(),
                "--repositories", json.dumps([{"id": "api", "path": str(self.repo)},
                                              {"id": "service", "path": str(consumer)}]),
                "--read-policy", json.dumps({"read_excludes": {"api": ["private"]} if excluded else {}, "inherited_read_policy": None}),
                "--host", "codex", "--executable", str(self.executable)]
        launched = subprocess.run(args, cwd=self.project, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, launched.returncode, launched.stderr)
        self.assertEqual("running", json.loads(launched.stdout)["status"])
        contract = str(run / "contract.json")
        limit = time.monotonic() + 180
        while time.monotonic() < limit and not (run / "operations/supervisor-config.json").exists():
            time.sleep(.05)
        self.assertTrue((run / "operations/supervisor-config.json").exists(), "controller was not started")
        self.addCleanup(supervisor.stop, contract)
        # Guarding every path under a read exclusion is substantially slower when
        # multiple end-to-end workers audit histories in parallel.
        limit = time.monotonic() + getattr(self, "handoff_timeout", 1200 if excluded else 480)
        outcome = {}
        changed = False
        while time.monotonic() < limit:
            outcome = supervisor.status(contract)
            if drift and not changed and (run / "checker-waiting").exists():
                producer_file.write_text("concurrent producer change\n")
                (run / "checker-release").touch()
                changed = True
            if outcome["status"] in {"blocked", "completed"}:
                break
            time.sleep(.25 if excluded else .05)
        if drift:
            self.assertTrue(changed)
            self.assertEqual("blocked", outcome.get("status"), outcome)
            self.assertEqual("concurrent producer change\n", producer_file.read_text())
            self.assertNotEqual("verified", workflow.history(run / "service")[-1][2]["status"])
            return
        if wrong_dependency:
            self.assertEqual("blocked", outcome.get("status"), outcome)
            self.assertIn("evidence differs from the checker source", outcome.get("reason", ""))
            self.assertNotEqual("verified", workflow.history(run / "service")[-1][2]["status"])
            return
        self.assertEqual("completed", outcome.get("status"), {"outcome": outcome,
            "states": {repo: [event[2]["status"] for event in workflow.history(run / repo)] for repo in repos}})
        self.assertEqual("verified", workflow.history(run / "api")[-1][2]["status"])
        consumer_history = workflow.history(run / "service")
        self.assertEqual(["initialized", "ready", "implemented", "pre-review-passed", "reviewed", "gates-passed", "verified"],
                         [event[2]["status"] for event in consumer_history])
        self.assertEqual("after\n", consumer_file.read_text())
        verified = consumer_history[-1][2]
        value = workflow.contract(contract)
        paths = workflow.validate_repo_handoff_consumption(value, "service", verified)
        self.assertTrue(paths)
        handoff_path = next(path for path in paths if "/handoffs/" in path)
        self.assertIn(handoff_path, verified["artifact_hashes"])
        self.assertEqual("valid", workflow.validate_history(contract, "service")["status"])
        if cross:
            assessment = json.loads(Path(verified["assessment_path"]).read_text())
            row = next(item for item in assessment["criteria"] if item["criterion_id"] == "fix.cross")
            evidence = json.loads(Path(row["evidence_paths"][0]).read_text())
            producer_manifest = Path(evidence["dependency_manifests"]["api"])
            self.assertEqual(workflow.sha(producer_manifest), verified["artifact_hashes"][str(producer_manifest)])
            original = producer_manifest.read_bytes()
            producer_manifest.write_bytes(original + b" ")
            try:
                with self.assertRaises(ValueError):
                    workflow.validate_history(contract, "service")
            finally:
                producer_manifest.write_bytes(original)
        self.source.write_text("producer changed after verification\n")
        try:
            self.assertTrue(workflow.validate_repo_handoff_consumption(value, "service", verified, current=False))
            self.assertEqual("valid", workflow.validate_history(contract, "service")["status"])
            with self.assertRaises(ValueError):
                workflow.validate_repo_handoff_consumption(value, "service", verified)
        finally:
            self.source.write_text("after\n")

    def test_controller_initializes_scoped_contract_and_completes_fix(self):
        self.c["telemetry_policy"].update(agent_implementation_required=True, agent_repair_required=True,
            agent_gate_repair_required=True, agent_checker_required=True, agent_plan_gap_required=True)
        self.c["author_rotation"] = "capsule"
        self.c["criteria"][0]["kind"] = "static"
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", "print('runtime ok')"]}
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        descriptor = schedule.setup.descriptor_path(self.contract, "api")
        descriptor.parent.mkdir(parents=True, exist_ok=True)
        descriptor.write_text(json.dumps({"schema_version": 1, "run_id": self.run.name, "repo": "api",
            "contract_sha256": workflow.sha(self.contract), "scope": ["source.txt"],
            "source_scope": ["source.txt"], "excludes": []}))
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        checked = {"assessment": {"requirements_match": True, "criteria": [{"criterion_id": "fix.ac-1",
                   "implementation": "met", "verification": "verified", "reason": "inspected source",
                   "evidence_paths": ["evidence:inspection-1"]}]},
                   "static_evidence": [{"id": "inspection-1", "criterion_id": "fix.ac-1",
                       "assertion": "correct behavior is present", "sites": ["source.txt"],
                       "environment": "fixture", "data_scope": "null"}]}
        dispatcher = ('\nif prompt.startswith("Bound assessment inputs"):\n'
                      '    answer=json.dumps(' + repr(checked) + ')\n'
                      '    for e in [{"type":"thread.started","thread_id":"checker-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n'
                      'if prompt.startswith("Bound review inputs"):\n'
                      '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                      '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatcher))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 480
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] in {"blocked", "completed"}:
                break
            time.sleep(.05)
        self.assertEqual("completed", outcome["status"], outcome)
        events = workflow.history(self.run / "api")
        self.assertEqual(["initialized", "ready", "implemented", "pre-review-passed", "reviewed", "gates-passed", "verified"],
                         [event[2]["status"] for event in events])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_runs_preflight_before_author_from_initialized_state(self):
        self.c["telemetry_policy"]["agent_implementation_required"] = True
        self.c["preflight_checks"]["api"][0] = {"id": "env.runtime", "kind": "empirical",
            "verification": "runtime probe succeeds", "argv": [sys.executable, "-I", "-B", "-c", "print('runtime ok')"]}
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        self.move("initialized")
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        reviewer = ('\nif not prompt.startswith("Bound implementation inputs"):\n'
                    '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                    '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                    '    sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + reviewer))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 240
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("gates-passed", outcome.get("stage"), outcome)
        events = workflow.history(self.run / "api")
        self.assertEqual(["initialized", "ready", "implemented", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in events[-6:]])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_retries_unchanged_initial_author_before_review(self):
        self.c["telemetry_policy"]["agent_implementation_required"] = True
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        self.ready()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        marker = self.project / "first-author-attempt"
        dispatcher = ('\nif prompt.startswith("Bound implementation inputs") and not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                      '    pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                      '    for e in [{"type":"thread.started","thread_id":"first-writer"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n'
                      'if prompt.startswith("Bound review inputs"):\n'
                      '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                      '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatcher))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 240
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("gates-passed", outcome.get("stage"), outcome)
        events = workflow.history(self.run / "api")
        self.assertEqual(["ready", "implemented", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in events[-5:]])
        self.assertIn("-retry-1", events[-4][2]["implementation_phase_id"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_recovers_partial_author_and_continues_to_gates(self):
        self.c["telemetry_policy"]["agent_implementation_required"] = True
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        self.ready()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        marker = self.project / "first-partial-author"
        inherited = self.project / "recovered-partial-author"
        reviewer = ('\nif prompt.startswith("Bound review inputs"):\n'
                    '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                    '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                    '    sys.exit(0)\n')
        partial = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                   ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                   ' call("begin-edit", "source.txt")\n'
                   ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                   ' for e in [{"type":"thread.started","thread_id":"first-writer"},'
                   '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                   '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                   ' sys.exit(0)\n'
                   'assert (pathlib.Path(task["repo_path"]) / "source.txt").read_text() == "partial\\n"\n'
                   'pathlib.Path(' + repr(str(inherited)) + ').touch()\n')
        script = author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + reviewer)
        script = script.replace('call("begin-edit", "source.txt")\n', partial + 'call("begin-edit", "source.txt")\n', 1)
        self.executable.write_text(script)
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 300
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("gates-passed", outcome.get("stage"), outcome)
        self.assertTrue(inherited.exists())
        events = workflow.history(self.run / "api")
        self.assertEqual(["ready", "implemented", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in events[-5:]])
        self.assertIn("-retry-1", events[-4][2]["implementation_phase_id"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_runs_author_review_and_gates_from_ready(self):
        self.c["telemetry_policy"]["agent_implementation_required"] = True
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        self.ready()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        reviewer = ('\nif not prompt.startswith("Bound implementation inputs"):\n'
                    '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                    '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                    '    sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + reviewer))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 180
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("blocked", outcome["status"], outcome)
        self.assertEqual("gates-passed", outcome.get("stage"), outcome)
        events = workflow.history(self.run / "api")
        self.assertEqual(["ready", "implemented", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in events[-5:]])
        self.assertEqual("writer-id", events[-4][2]["original_agent_id"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.meta["description"] = "different original request"
        self.save("run.json", self.meta)
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_controller_repairs_review_finding_and_runs_fresh_review(self):
        self.exercise_controller_review_repair(partial=False)

    def test_controller_retries_partial_review_repair_and_runs_fresh_review(self):
        self.exercise_controller_review_repair(partial=True)

    def exercise_controller_review_repair(self, *, partial):
        self.c["telemetry_policy"].update(agent_implementation_required=True, agent_repair_required=True)
        self.c["author_rotation"] = "capsule"
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        self.ready()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "null returns wrong result", "verification_expectation": "verify result",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "empirical"}
        body = json.loads(Path(self.review([finding])).read_text())
        self.response.write_text(json.dumps(body))
        repair_code = "\n".join(repair_script("repair-id").splitlines()[1:]).replace(
            "prompt = sys.stdin.read()", "prompt = _dispatch_prompt", 1)
        if getattr(self, "protected_repair", False):
            injection = '(pathlib.Path(task["repo_path"]) / "generated.log").write_text("overwritten\\n")\n'
            repair_code = repair_code.replace('call("begin-edit", "source.txt")\n',
                                              injection + 'call("begin-edit", "source.txt")\n', 1)
        if partial:
            marker = self.project / "first-partial-review-repair"
            first = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                     ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                     ' call("begin-edit", "source.txt")\n'
                     ' (pathlib.Path(task["repo_path"]) / "source.txt").write_text("partial\\n")\n'
                     ' for e in [{"type":"thread.started","thread_id":"first-repair"},'
                     '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                     '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                     ' sys.exit(0)\n'
                     'assert (pathlib.Path(task["repo_path"]) / "source.txt").read_text() == "partial\\n"\n')
            repair_code = repair_code.replace('call("begin-edit", "source.txt")\n', first + 'call("begin-edit", "source.txt")\n', 1)
        dispatcher = ('\nif prompt.startswith("Bound review repair inputs"):\n'
                      '    _dispatch_prompt=prompt\n    exec(' + repr(repair_code) + ')\n    sys.exit(0)\n'
                      'if prompt.startswith("Bound review inputs"):\n'
                      '    context=json.loads(prompt.splitlines()[1])\n'
                      '    previous=json.loads(pathlib.Path(context["state_path"]).read_text())\n'
                      '    body=json.loads(pathlib.Path(' + repr(str(self.response)) + ').read_text())\n'
                      '    if previous.get("latest_review_round",0):\n'
                      '        applied=json.loads(pathlib.Path(previous["applied_path"]).read_text())\n'
                      '        proof=applied["applied"][0]["evidence_paths"][0]\n'
                      '        body["findings"]=[]\n'
                      '        body["dispositions"]=[{"id":"api-1","status":"resolved",'
                      '"reason":"original case verified","evidence_paths":[proof]}]\n'
                      '    answer=json.dumps({"review":body,"static_evidence":[]})\n'
                      '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatcher))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + getattr(self, "review_repair_timeout", 180)
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("blocked", outcome["status"], outcome)
        if getattr(self, "protected_repair", False):
            self.assertNotEqual("gates-passed", outcome.get("stage"), outcome)
            starts = [json.loads(path.read_text()) for path in (self.run / "telemetry").glob("auto-repair-*-start.json")]
            records = [item["writer_git_source"] for item in starts if item.get("writer_git_source", {}).get("protection")]
            self.assertTrue(records)
            protected = json.loads(Path(records[0]["protection"]["path"]).read_text())
            self.assertEqual("protected user content\n", (Path(protected["baseline_dir"]) / "generated.log").read_text())
            return
        self.assertEqual("gates-passed", outcome.get("stage"), outcome)
        events = workflow.history(self.run / "api")
        self.assertEqual(["needs-fix", "edited-unverified", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in events[-5:]])
        self.assertEqual((1, 2), (events[-1][2]["review_fix_count"], events[-1][2]["latest_review_round"]))
        if partial:
            self.assertIn("-retry-1", events[-4][2]["repair_phase_id"])
        self.assertEqual("fixed\n", self.source.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_repairs_failed_gate_and_repeats_review_and_gates(self):
        self.c["telemetry_policy"].update(agent_implementation_required=True, agent_gate_repair_required=True)
        self.c["author_rotation"] = "capsule"
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.c["required_gates"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c",
            "import pathlib; assert pathlib.Path('source.txt').read_text() == 'fixed\\n'"]
        self.save("contract.json", self.c)
        self.ready()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        repair_code = "\n".join(gate_repair_script("gate-repair-id").splitlines()[1:]).replace(
            "prompt = sys.stdin.read()", "prompt = _dispatch_prompt", 1)
        dispatcher = ('\nif prompt.startswith("Bound gate repair inputs"):\n'
                      '    _dispatch_prompt=prompt\n    exec(' + repr(repair_code) + ')\n    sys.exit(0)\n'
                      'if prompt.startswith("Bound review inputs"):\n'
                      '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                      '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n')
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatcher))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 180
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("blocked", outcome["status"], outcome)
        self.assertEqual("gates-passed", outcome.get("stage"), outcome)
        events = workflow.history(self.run / "api")
        self.assertEqual(["reviewed", "edited-unverified", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in events[-5:]])
        self.assertEqual((1, 0, 2), (events[-1][2]["gate_fix_count"], events[-1][2]["review_fix_count"],
                                    events[-1][2]["latest_review_round"]))
        self.assertEqual("fixed\n", self.source.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_repairs_failed_pre_review_with_static_check_and_deliverable(self):
        self.test_controller_repairs_failed_pre_review_before_independent_review(static=True)

    def test_controller_repairs_failed_pre_review_before_independent_review(self, static=False):
        self.c["telemetry_policy"].update(agent_implementation_required=True, agent_gate_repair_required=True)
        self.c["author_rotation"] = "capsule"
        check = self.c["pre_review_checks"]["api"][0]
        check.pop("command")
        check["argv"] = [sys.executable, "-I", "-B", "-c",
                         "import pathlib; assert pathlib.Path('source.txt').read_text() == 'fixed\\n'"]
        if static:
            self.c["pre_review_checks"]["api"].append({"id": "early.static", "kind": "static", "verification": "inspect source"})
            self.c["deliverables"] = {"api": [{"id": "result", "path": str(self.source),
                "criterion_ids": ["fix.ac-1"], "required_at": {"scope": "repo"}}]}
        self.save("contract.json", self.c)
        self.ready()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        repair_code = "\n".join(gate_repair_script("pre-review-repair-id").splitlines()[1:]).replace(
            "prompt = sys.stdin.read()", "prompt = _dispatch_prompt", 1)
        dispatcher = ('\nif prompt.startswith("Bound gate repair inputs"):\n'
                      '    _dispatch_prompt=prompt\n    exec(' + repr(repair_code) + ')\n    sys.exit(0)\n'
                      'if prompt.startswith("Bound review inputs"):\n'
                      '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                      '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                      '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                      '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                      '    sys.exit(0)\n')
        if static:
            static_dispatch = ('\nif prompt.startswith("Bound static inspection inputs"):\n'
                '    answer=json.dumps({"checks":[{"id":"early.static","status":"passed",'
                '"assertion":"source inspected","sites":["source.txt"],"reason":"inspected source"}]})\n'
                '    for e in [{"type":"thread.started","thread_id":"static-inspector"},'
                '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n    sys.exit(0)\n')
            reviewer = ('    ctx=json.loads(prompt.splitlines()[1])\n'
                '    state=json.loads(pathlib.Path(ctx["state_path"]).read_text())\n'
                '    manifest=state["deliverable_manifest_path"]\n'
                '    review=json.loads(pathlib.Path(' + repr(str(self.response)) + ').read_text())\n'
                '    import hashlib\n'
                '    review["review"]["deliverable_binding"]={"path":manifest,"sha256":hashlib.sha256(pathlib.Path(manifest).read_bytes()).hexdigest()}\n'
                '    answer=json.dumps(review)\n')
            dispatcher = static_dispatch + dispatcher.replace(
                '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n', reviewer)
        self.executable.write_text(author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + dispatcher))
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + (600 if static else 180)
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        diagnostics = self.run / "operations/supervisor-stderr"
        self.assertEqual("gates-passed", outcome.get("stage"),
                         {**outcome, "supervisor_stderr": diagnostics.read_text()[-12000:] if diagnostics.exists() else ""})
        events = workflow.history(self.run / "api")
        self.assertEqual(["implemented", "edited-unverified", "pre-review-passed", "reviewed", "gates-passed"],
                         [event[2]["status"] for event in events[-5:]])
        self.assertEqual((1, 1), (events[-1][2]["gate_fix_count"], events[-1][2]["latest_review_round"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_stop_and_resume_preserves_active_author_edits(self):
        self.c["telemetry_policy"]["agent_implementation_required"] = True
        self.c["pre_review_checks"]["api"][0].pop("command")
        self.c["pre_review_checks"]["api"][0]["argv"] = [sys.executable, "-I", "-B", "-c", "print('early passed')"]
        self.save("contract.json", self.c)
        self.ready()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        marker, release = self.project / "author-edited", self.project / "release-author"
        reviewer = ('\nif not prompt.startswith("Bound implementation inputs"):\n'
                    '    answer=pathlib.Path(' + repr(str(self.response)) + ').read_text()\n'
                    '    for e in [{"type":"thread.started","thread_id":"reviewer-id"},'
                    '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                    '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n'
                    '    sys.exit(0)\n')
        pause = ('import time\nmarker=pathlib.Path(' + repr(str(marker)) + ')\n'
                 'release=pathlib.Path(' + repr(str(release)) + ')\nmarker.touch()\n'
                 'while not release.exists(): time.sleep(.02)\n')
        code = author_script().replace("prompt = sys.stdin.read()\n", "prompt = sys.stdin.read()\n" + reviewer)
        self.executable.write_text(code.replace('rows = evidence / "rows.json"', pause + 'rows = evidence / "rows.json"'))
        args = (self.project, self.contract, "codex", str(self.executable))
        supervisor.start(*args)
        self.addCleanup(supervisor.stop, self.contract)
        self.addCleanup(release.touch)
        deadline = time.monotonic() + 40
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertTrue(marker.exists())
        self.assertEqual("after\n", self.source.read_text())
        self.assertEqual("stopping", supervisor.stop(self.contract)["status"])
        deadline = time.monotonic() + 30
        outcome = {}
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "stopped":
                break
            time.sleep(.05)
        self.assertEqual("stopped", outcome["status"])
        self.assertEqual("ready", workflow.history(self.run / "api")[-1][2]["status"])
        release.touch()
        self.assertEqual("running", supervisor.start(*args)["status"])
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            outcome = supervisor.status(self.contract)
            if outcome["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("gates-passed", outcome.get("stage"), outcome)
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-implement-*-task.json"))))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_deadline_is_bound_to_the_run_and_cannot_reset_on_resume(self):
        self.ready()
        self.implement()
        with patch.object(schedule.review, "advance", side_effect=AssertionError("must not dispatch")):
            result = self.step(now=self.now + timedelta(days=2))
        self.assertEqual("Autonomous deadline reached", result["reason"])
        self.assertFalse(list((self.run / "operations").glob("*-task.json")))
        self.meta["started_at"] = self.now.isoformat()
        self.save("run.json", self.meta)
        with self.assertRaisesRegex(ValueError, "Scheduler binding differs"):
            self.step(now=self.now + timedelta(seconds=1))

    def test_requires_user_authorization(self):
        self.c.pop("autonomy")
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "autonomy authorization"):
            self.step()
        self.assertFalse((self.run / "operations/scheduler-start.json").exists())

    def test_missing_model_configuration_never_dispatches_a_reviewer(self):
        self.ready()
        self.implement()
        (self.project / ".agents/agent-models.yaml").unlink()
        with self.assertRaisesRegex(ValueError, "Agent adapter check failed"):
            self.step()
        self.assertFalse(list((self.run / "operations").glob("*-dispatch.json")))
        self.assertEqual("pre-review-passed", workflow.history(self.run / "api")[-1][2]["status"])

    def test_adapter_sync_never_overwrites_a_symlink_target(self):
        self.ready()
        self.implement()
        role = self.project / ".codex/agents/reviewer.toml"
        external = self.root / "external-role.toml"
        external.write_text("untouched")
        role.unlink()
        role.symlink_to(external)
        with self.assertRaisesRegex(ValueError, "Agent adapter sync failed"):
            self.step()
        self.assertEqual("untouched", external.read_text())
        self.assertFalse(list((self.run / "operations").glob("*-dispatch.json")))

    def test_expired_run_does_not_start_a_controller(self):
        self.meta["started_at"] = (self.now - timedelta(days=2)).isoformat()
        self.save("run.json", self.meta)
        with self.assertRaisesRegex(ValueError, "deadline reached"):
            supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("not-started", supervisor.status(self.contract)["status"])

    def test_missing_host_executable_does_not_start_a_controller(self):
        missing = self.project / "missing-host"
        with self.assertRaisesRegex(ValueError, "missing or not executable"):
            supervisor.start(self.project, self.contract, "codex", str(missing))
        self.assertEqual("not-started", supervisor.status(self.contract)["status"])
        self.assertFalse((self.run / "operations/supervisor-config.json").exists())

    def test_run_cli_resume_before_start_reports_missing_configuration(self):
        result = subprocess.run([sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                                 "resume", "--contract", self.contract], cwd=self.project, capture_output=True, text=True)
        self.assertEqual(1, result.returncode)
        self.assertIn("start this run first", json.loads(result.stderr)["reason"])

    def test_missing_model_configuration_is_reported_before_controller_starts(self):
        (self.project / ".agents/agent-models.yaml").unlink()
        with self.assertRaisesRegex(ValueError, "Agent adapter check failed"):
            supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("not-started", supervisor.status(self.contract)["status"])
        self.assertFalse((self.run / "operations/supervisor-config.json").exists())

    def test_verified_fix_is_certified_and_reconciled_after_resume(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        deadline = time.monotonic() + 40
        outcome = {}
        while time.monotonic() < deadline:
            outcome = self.step()
            if outcome["status"] == "gates-passed":
                break
            self.assertNotEqual("blocked", outcome["status"], outcome)
            time.sleep(.02)
        self.assertEqual("gates-passed", outcome["status"])
        assessment = self.save("assessment.json", self.artifact(producer="orchestrator", requirements_match=True,
            criteria=[{"criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                       "reason": "the assertion exercises the original null scenario",
                       "evidence_paths": [self.evidence("fix.ac-1")]}]))
        self.move("verified", assessment_path=assessment)
        first = self.step()
        self.assertEqual("completed", first["status"])
        self.assertTrue(Path(first["certificate_path"]).is_file())
        self.assertEqual(first, self.step(now=self.now + timedelta(days=2)))
        self.source.write_text("changed after certification\n")
        with self.assertRaises(ValueError):
            self.step(now=self.now + timedelta(days=2))

    def test_autonomous_scheduler_requires_independent_review_policy(self):
        self.c["telemetry_policy"] = {"repair_phase_required": True}
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "operation-bound independent review"):
            self.step()
        with self.assertRaisesRegex(ValueError, "operation-bound independent review"):
            supervisor.start(self.project, self.contract, "codex", str(self.executable))
        self.assertFalse((self.run / "operations/scheduler-start.json").exists())

    def test_ready_state_without_author_operation_policy_is_not_dispatched(self):
        self.ready()
        outcome = self.step()
        self.assertEqual("blocked", outcome["status"])
        self.assertIn("operation-bound implementation policy", outcome["reason"])
        self.assertFalse(list((self.run / "operations").glob("auto-implement-*-dispatch.json")))

    def test_run_cli_controls_detached_controller_across_processes(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        started, release = self.project / "cli-agent-started", self.project / "cli-release"
        self.addCleanup(release.touch)
        code = self.executable.read_text().replace("sys.stdin.read()", "sys.stdin.read()\n"
            "import time\nmarker=pathlib.Path(" + repr(str(started)) + ")\n"
            "release=pathlib.Path(" + repr(str(release)) + ")\nmarker.touch()\n"
            "while not release.exists(): time.sleep(.02)")
        self.executable.write_text(code)
        def cli(command, *extra):
            result = subprocess.run([sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_run.py",
                                     command, "--contract", self.contract, *extra], cwd=self.project,
                                    capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
            return json.loads(result.stdout)
        self.assertEqual("not-started", cli("status")["status"])
        self.assertEqual("running", cli("start", "--host", "codex", "--executable", str(self.executable))["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 120
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertTrue(started.exists())
        self.assertEqual("running", cli("resume")["status"])
        self.assertIn(cli("stop")["status"], {"stopping", "not-running"})
        deadline = time.monotonic() + 60
        result = {}
        while time.monotonic() < deadline:
            result = cli("status")
            if result["status"] == "stopped":
                break
            time.sleep(.05)
        self.assertEqual("stopped", result["status"], result)
        release.touch()
        self.assertEqual("running", cli("resume")["status"])
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            result = cli("status")
            if result["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("gates-passed", result.get("stage"), result)
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-review-*-task.json"))))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_detached_supervisor_stops_and_resumes_without_repeating_active_review(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        started, release = self.project / "agent-started", self.project / "release"
        self.addCleanup(release.touch)
        code = self.executable.read_text().replace("sys.stdin.read()", "sys.stdin.read()\n"
            "import time\nmarker=pathlib.Path(" + repr(str(started)) + ")\n"
            "release=pathlib.Path(" + repr(str(release)) + ")\nmarker.touch()\n"
            "while not release.exists(): time.sleep(.02)")
        self.executable.write_text(code)
        args = (self.project, self.contract, "codex", str(self.executable))
        self.assertEqual("not-started", supervisor.status(self.contract)["status"])
        self.assertEqual("running", supervisor.start(*args)["status"])
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 120
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(started.exists())
        with self.assertRaisesRegex(ValueError, "already running"):
            supervisor.start(*args)
        lock_path = self.run / "operations/supervisor.lock"
        saved_lock = lock_path.with_name("supervisor-original.lock")
        lock_path.rename(saved_lock)
        lock_path.touch(mode=0o600)
        try:
            with self.assertRaisesRegex(ValueError, "lock was replaced"):
                supervisor.status(self.contract)
            # A concurrent control operation can reject start before it reaches the replaced lock.
            with self.assertRaisesRegex(ValueError, "lock was replaced|already running"):
                supervisor.start(*args)
        finally:
            lock_path.unlink()
            saved_lock.rename(lock_path)
        self.assertEqual("stopping", supervisor.stop(self.contract)["status"])
        again = supervisor.stop(self.contract)["status"]
        self.assertIn(again, {"stopping", "not-running"})
        deadline = time.monotonic() + 60
        observed = {}
        while time.monotonic() < deadline:
            observed = supervisor.status(self.contract)
            if observed["status"] == "stopped":
                break
            time.sleep(.05)
        self.assertEqual("stopped", observed["status"])
        self.assertEqual("pre-review-passed", workflow.history(self.run / "api")[-1][2]["status"])
        release.touch()
        self.assertEqual("running", supervisor.start(*args)["status"])
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            observed = supervisor.status(self.contract)
            if observed["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("blocked", observed["status"])
        self.assertEqual("gates-passed", observed["stage"])
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-review-*-task.json"))))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_controller_crash_is_detected_and_resume_reuses_active_review(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        started, release = self.project / "agent-started", self.project / "release"
        self.addCleanup(release.touch)
        code = self.executable.read_text().replace("sys.stdin.read()", "sys.stdin.read()\n"
            "import time\nmarker=pathlib.Path(" + repr(str(started)) + ")\n"
            "release=pathlib.Path(" + repr(str(release)) + ")\nmarker.touch()\n"
            "while not release.exists(): time.sleep(.02)")
        self.executable.write_text(code)
        args = (self.project, self.contract, "codex", str(self.executable))
        process = supervisor.start(*args)
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 120
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(started.exists())
        os.kill(process["pid"], signal.SIGKILL)
        deadline = time.monotonic() + 120
        observed = {}
        attempts = self.run / "operations/controller-recovery"
        interrupted = []
        while time.monotonic() < deadline:
            observed = supervisor.status(self.contract)
            if observed["status"] == "interrupted":
                interrupted.append(observed)
            if list(attempts.glob("*/attempt-1.json")) and observed["status"] == "running":
                break
            time.sleep(.05)
        self.assertEqual("running", observed["status"], observed)
        self.assertEqual([], interrupted)
        self.assertTrue(list(attempts.glob("*/attempt-1.json")))
        release.touch()
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            observed = supervisor.status(self.contract)
            if observed["status"] == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("blocked", observed["status"])
        self.assertEqual("gates-passed", observed["stage"])
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-review-*-task.json"))))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_stop_during_controller_restart_preserves_crash_budget(self):
        self.ready()
        self.implement()
        body = json.loads(Path(self.review()).read_text())
        self.response.write_text(json.dumps({"review": body, "static_evidence": []}))
        started, release = self.project / "agent-started", self.project / "release"
        self.addCleanup(release.touch)
        code = self.executable.read_text().replace("sys.stdin.read()", "sys.stdin.read()\n"
            "import time\nmarker=pathlib.Path(" + repr(str(started)) + ")\n"
            "release=pathlib.Path(" + repr(str(release)) + ")\nmarker.touch()\n"
            "while not release.exists(): time.sleep(.02)")
        self.executable.write_text(code)
        args = (self.project, self.contract, "codex", str(self.executable))
        process = supervisor.start(*args)
        self.addCleanup(supervisor.stop, self.contract)
        deadline = time.monotonic() + 180
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertTrue(started.exists())
        os.kill(process["pid"], signal.SIGKILL)
        operations = self.run / "operations"
        while not list(operations.glob("supervisor-restart-" + "[0-9a-f]" * 32 + ".json")) and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(list(operations.glob("supervisor-restart-" + "[0-9a-f]" * 32 + ".json")))
        self.assertEqual("stopping", supervisor.stop(self.contract)["status"])
        status = {}
        while time.monotonic() < deadline:
            status = supervisor.status(self.contract)
            if status.get("status") == "stopped":
                break
            time.sleep(.05)
        self.assertEqual("stopped", status.get("status"), status)
        attempts = list((operations / "controller-recovery").glob("*/attempt-*.json"))
        self.assertEqual(1, len(attempts))
        resumed = supervisor.start(*args)
        self.assertEqual("running", resumed["status"])
        guard_started = False
        while time.monotonic() < deadline:
            state = supervisor.status(self.contract)
            guard_started = state.get("status") == "running" and state.get("last_result", {}).get("status") == "running"
            if guard_started:
                break
            time.sleep(.05)
        self.assertTrue(guard_started)
        os.kill(resumed["pid"], signal.SIGKILL)
        while time.monotonic() < deadline:
            status = supervisor.status(self.contract)
            if status.get("status") == "blocked":
                break
            time.sleep(.05)
        self.assertEqual("blocked", status.get("status"), status)
        self.assertEqual("Detached controller exited unexpectedly", status.get("reason"))
        self.assertEqual(2, len(list((operations / "controller-recovery").glob("*/attempt-*.json"))))


if __name__ == "__main__":
    unittest.main()
