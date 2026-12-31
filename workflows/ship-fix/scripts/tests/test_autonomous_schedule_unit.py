"""Scheduler decisions with isolated collaborator doubles and no lifecycle setup."""

from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch


path = Path(__file__).resolve().parents[2] / "lib" / "autonomous_schedule.py"
spec = importlib.util.spec_from_file_location("schedule_unit_subject", path)
schedule = importlib.util.module_from_spec(spec)
spec.loader.exec_module(schedule)

bootstrap_path = path.with_name("autonomous_bootstrap.py")
bootstrap_spec = importlib.util.spec_from_file_location("bootstrap_unit_subject", bootstrap_path)
bootstrap = importlib.util.module_from_spec(bootstrap_spec)
bootstrap_spec.loader.exec_module(bootstrap)


class AutonomousScheduleUnitTests(unittest.TestCase):
    def setUp(self):
        self.root = Path("/")
        self.project = Path("/project")
        self.run = Path("/run")
        self.contract = "/run/contract.json"
        self.executable = self.project / "codex"
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def test_sliced_failed_checks_request_independent_attribution(self):
        value = {"slice_schedules": {"api": {"path": "schedule"}},
                 "telemetry_policy": {"agent_slice_implementation_required": True}}
        failed = {"status": "blocked", "phase_status": "failed", "phase_id": "check-phase"}
        checker = type("Checker", (), {"advance": lambda *args, **kwargs: {
            "status": "attributed", "phase_id": "independent-checker", "attribution_path": "/run/attribution.json"}})()
        with patch.object(schedule, "load", return_value=checker):
            for kind in ("pre-review", "gates"):
                result = schedule.attribute_sliced_failure(self.project, Path(self.contract), value, "api", "codex",
                                                           str(self.executable), kind, failed)
                self.assertEqual("blocked", result["status"])
                self.assertEqual("check-phase", result["failed_phase_id"])
                self.assertEqual("independent-checker", result["phase_id"])
                self.assertEqual("/run/attribution.json", result["attribution_path"])
            self.assertIs(failed, schedule.attribute_sliced_failure(self.project, Path(self.contract), {}, "api", "codex",
                                                                    str(self.executable), "gates", failed))
            unavailable = {**failed, "phase_status": "blocked"}
            self.assertIs(unavailable, schedule.attribute_sliced_failure(self.project, Path(self.contract), value, "api",
                                                                          "codex", str(self.executable), "gates", unavailable))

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
        value = {"repos": ["api", "service"], "preflight_checks": {"service": [{"kind": "empirical"}]},
                 "repo_handoffs": [{"producer": "api", "consumer": "service"}],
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
        self.assertEqual(("preflight", "initialized"), (result["stage"], result["lifecycle_status"]))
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


if __name__ == "__main__":
    unittest.main()
