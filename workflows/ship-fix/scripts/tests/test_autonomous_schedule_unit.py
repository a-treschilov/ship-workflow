"""Scheduler decisions with isolated collaborator doubles and no lifecycle setup."""

from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import tempfile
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

    def test_reserved_failed_check_with_read_exclusions_reports_reconciliation(self):
        value = {"repos": ["repo"]}
        reference = {"path": "/run/auth.json", "sha256": "sha"}
        events = [(1, Path("/run/repo/state-1.json"), {"status": "implemented", "slice_failed_check_reservation": reference})]
        with patch.object(schedule.workflow, "digest", return_value={"status": "ok", "current_status": "implemented"}), \
             patch.object(schedule.workflow, "history", return_value=events), \
             patch.object(schedule.workflow, "validate_history"), \
             patch.object(schedule.workflow, "pending_slice_failed_check", side_effect=ValueError(
                 "Failed-check reservation with read exclusions requires reconciliation")):
            result = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable), self.now)
        self.assertEqual("slice-check-repair", result["stage"])
        self.assertEqual("inspect-evidence", result["next_action"])
        self.assertEqual(reference["path"], result["authorization_path"])

    def test_inherited_restrictions_report_reservation_before_unavailable_audit(self):
        value = {"repos": ["repo"], "slice_schedules": {"repo": {}}}
        reference = {"path": "/run/auth.json", "sha256": "sha"}
        events = [(1, Path("/run/repo/state-1.json"), {"status": "implemented", "slice_failed_check_reservation": reference})]
        with patch.object(schedule.workflow, "helper_contract_binding", return_value=((("/private", ("file",)),), None)), \
             patch.object(schedule.workflow, "history", return_value=events), \
             patch.object(schedule.workflow, "digest", side_effect=AssertionError("unsupported audit was called")) as digest:
            result = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable), self.now)
        self.assertEqual("slice-check-repair", result["stage"])
        self.assertEqual("inspect-evidence", result["next_action"])
        self.assertEqual(reference["path"], result["authorization_path"])
        self.assertEqual("unavailable", result["diagnostic"]["history_audit"])
        digest.assert_not_called()

    def test_inherited_restrictions_preserve_structured_history_error(self):
        value = {"repos": ["repo"], "slice_schedules": {"repo": {}}}
        failure = {"status": "failed", "errors": {"history": "Malformed lifecycle state"}}
        with patch.object(schedule.workflow, "helper_contract_binding", return_value=((("/private", ("file",)),), None)), \
             patch.object(schedule.workflow, "history", side_effect=ValueError("Malformed lifecycle state")), \
             patch.object(schedule.workflow, "digest", return_value=failure) as digest:
            result = schedule._step(self.project, Path(self.contract), value, "codex", str(self.executable), self.now)
        self.assertEqual("Lifecycle digest failed", result["reason"])
        self.assertEqual(failure, result["digest"])
        digest.assert_called_once()

    def test_direct_new_policy_step_carries_selected_contract_binding(self):
        value = {"autonomy": {"amendment_operation_binding": True}}
        digest = hashlib.sha256(b"contract").hexdigest()
        def observe(*args, **kwargs):
            binding = schedule.runtime.state.controller_binding.current()
            self.assertEqual(self.contract, binding["contract_path"])
            self.assertEqual(digest, binding["contract_sha256"])
            self.assertEqual(digest, kwargs["expected_contract_sha256"])
            return {"status": "running"}
        with patch.object(schedule.workflow, "contract", return_value=value), \
             patch.object(schedule.runtime.state, "capture_open", return_value=io.BytesIO(b"contract")), \
             patch.object(schedule, "_bound_step", side_effect=observe):
            self.assertEqual("running", schedule.step(str(self.project), self.contract, "codex", str(self.executable))["status"])

    def test_direct_step_selects_protocol_from_hash_checked_contract(self):
        current = {"autonomy": {"amendment_operation_binding": True}}
        digest = hashlib.sha256(b"contract").hexdigest()
        def observe(*args, **kwargs):
            self.assertEqual(digest, schedule.runtime.state.controller_binding.current()["contract_sha256"])
            return {"status": "running"}
        with patch.object(schedule.workflow, "contract", return_value=current) as contract, \
             patch.object(schedule.runtime.state, "capture_open", return_value=io.BytesIO(b"contract")), \
             patch.object(schedule, "_bound_step", side_effect=observe):
            schedule.step(str(self.project), self.contract, "codex", str(self.executable))
        self.assertEqual({"expected_sha256": digest}, contract.call_args.kwargs)

    def test_direct_step_keeps_existing_controller_binding(self):
        policy, digest = (("/project", ("private",)),), "a" * 64
        def observe(*args, **kwargs):
            self.assertEqual(policy, kwargs["inherited_policy"])
            self.assertEqual(digest, kwargs["expected_contract_sha256"])
            return {"status": "running"}
        with schedule.runtime.state.controller_binding.scope(self.contract, policy, digest), \
             patch.object(schedule.runtime.state, "capture_open", side_effect=AssertionError("unexpected unbound read")), \
             patch.object(schedule, "_bound_step", side_effect=observe):
            self.assertEqual("running", schedule.step(str(self.project), self.contract, "codex", str(self.executable))["status"])

    def test_direct_legacy_step_also_propagates_contract_binding(self):
        digest = hashlib.sha256(b"contract").hexdigest()
        def observe(*args, **kwargs):
            self.assertEqual(digest, schedule.runtime.state.controller_binding.current()["contract_sha256"])
            return {"status": "running"}
        with patch.object(schedule.workflow, "contract", return_value={"autonomy": {}}), \
             patch.object(schedule.runtime.state, "capture_open", return_value=io.BytesIO(b"contract")), \
             patch.object(schedule, "_bound_step", side_effect=observe):
            self.assertEqual("running", schedule.step(str(self.project), self.contract, "codex", str(self.executable))["status"])

    def test_sliced_failed_checks_request_independent_attribution(self):
        value = {"slice_schedules": {"api": {"path": "schedule"}},
                 "telemetry_policy": {"agent_slice_implementation_required": True}}
        failed = {"status": "blocked", "phase_status": "failed", "phase_id": "check-phase"}
        checker = type("Checker", (), {"advance": lambda *args, **kwargs: {
            "status": "attributed", "phase_id": "independent-checker", "attribution_path": "/run/attribution.json",
            "attribution_sha256": "a" * 64}})()
        authorizer = type("Authorizer", (), {"PublicationUncertain": RuntimeError, "publish": lambda *args, **kwargs: {
            "path": "/run/authorization.json", "sha256": "b" * 64}})()
        reservation = type("Reservation", (), {"reserve": lambda *args, **kwargs: {
            "state_path": "/run/reservation.json"}})()
        modules = {"slice_failed_check_attribution": checker, "slice_failed_check_authorization": authorizer,
                   "slice_failed_check_reservation": reservation}
        with patch.object(schedule, "load", side_effect=modules.__getitem__):
            for kind in ("pre-review", "gates"):
                result = schedule.attribute_sliced_failure(self.project, Path(self.contract), value, "api", "codex",
                                                           str(self.executable), kind, failed)
                self.assertEqual("recorded", result["status"])
                self.assertEqual("/run/reservation.json", result["reservation_path"])
                self.assertEqual("check-phase", result["failed_phase_id"])
                self.assertEqual("independent-checker", result["phase_id"])
                self.assertEqual("/run/attribution.json", result["attribution_path"])
                self.assertEqual("/run/authorization.json", result["authorization_path"])
            self.assertIs(failed, schedule.attribute_sliced_failure(self.project, Path(self.contract), {}, "api", "codex",
                                                                    str(self.executable), "gates", failed))
            unavailable = {**failed, "phase_status": "blocked"}
            self.assertIs(unavailable, schedule.attribute_sliced_failure(self.project, Path(self.contract), value, "api",
                                                                          "codex", str(self.executable), "gates", unavailable))

    def test_attribution_refuses_excluded_helper_before_import(self):
        library = Path(schedule.__file__).absolute().parent
        value = {"slice_schedules": {"api": {"path": "schedule"}},
                 "telemetry_policy": {"agent_slice_implementation_required": True},
                 "_read_policy": ((str(library), ("slice_failed_check_attribution.py",)),)}
        failed = {"status": "blocked", "phase_status": "failed", "phase_id": "check-phase",
                  "observation": {"status": "finished"}}
        with patch.object(schedule, "load", side_effect=AssertionError("Excluded helper was imported")) as load:
            result = schedule.attribute_sliced_failure(self.project, Path(self.contract), value, "api", "codex",
                                                       str(self.executable), "gates", failed)
        load.assert_not_called()
        self.assertEqual(("uncertain", "observe", "check-phase"),
                         (result["status"], result["next_action"], result["failed_phase_id"]))
        self.assertEqual("failed", result["failed_phase_status"])
        self.assertEqual(failed["observation"], result["failed_check_observation"])
        self.assertTrue(result["reconciliation_required"])

    def test_attribution_refuses_unrelated_exclusions_until_observation_supports_them(self):
        value = {"slice_schedules": {"api": {"path": "schedule"}},
                 "telemetry_policy": {"agent_slice_implementation_required": True},
                 "_read_policy": ((str(self.project), ("private.py",)),)}
        failed = {"status": "blocked", "phase_status": "failed", "phase_id": "check-phase"}
        with patch.object(schedule, "load", side_effect=AssertionError("Unobservable operation was dispatched")) as load:
            result = schedule.attribute_sliced_failure(self.project, Path(self.contract), value, "api", "codex",
                                                       str(self.executable), "gates", failed)
        load.assert_not_called()
        self.assertIn("read exclusions", result["reason"])
        self.assertEqual("uncertain", result["status"])

    def test_uncertain_authorization_is_not_reported_as_a_clean_block(self):
        value = {"slice_schedules": {"api": {"path": "schedule"}},
                 "telemetry_policy": {"agent_slice_implementation_required": True}}
        failed = {"status": "blocked", "phase_status": "failed", "phase_id": "check-phase"}
        checker = type("Checker", (), {"advance": lambda *args, **kwargs: {
            "status": "attributed", "phase_id": "checker", "attribution_path": "/run/attribution.json",
            "attribution_sha256": "a" * 64}})()
        authorizer = schedule.load("slice_failed_check_authorization")
        with patch.object(schedule, "load", side_effect=lambda name: checker if name == "slice_failed_check_attribution" else authorizer), \
             patch.object(authorizer, "publish", side_effect=authorizer.PublicationUncertain("/run/auth.json", "lost response")):
            result = schedule.attribute_sliced_failure(self.project, Path(self.contract), value, "api", "codex",
                                                       str(self.executable), "gates", failed)
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["reconciliation_required"])
        self.assertEqual("/run/auth.json", result["authorization_path"])

    def test_running_attribution_does_not_inherit_the_failed_check_observation(self):
        value = {"slice_schedules": {"api": {"path": "schedule"}},
                 "telemetry_policy": {"agent_slice_implementation_required": True}}
        check_observation = {"status": "finished", "result": {"exit_code": 1}}
        failed = {"status": "blocked", "phase_status": "failed", "phase_id": "check-phase",
                  "technical_retries_used": 1, "technical_retries_limit": 2, "observation": check_observation}
        checker = type("Checker", (), {"advance": lambda *args, **kwargs: {
            "status": "running", "stage": "slice-check-attribution", "phase_id": "attribution-phase"}})()
        with patch.object(schedule, "load", return_value=checker):
            result = schedule.attribute_sliced_failure(self.project, Path(self.contract), value, "api", "codex",
                                                       str(self.executable), "gates", failed)
        self.assertEqual(check_observation, result["failed_check_observation"])
        self.assertEqual({"status": "unavailable", "possibly_live": True}, result["observation"])
        self.assertEqual(("check-phase", "attribution-phase"), (result["failed_phase_id"], result["phase_id"]))
        self.assertEqual("failed", result["failed_phase_status"])
        self.assertNotIn("phase_status", result)
        diagnosis = schedule.load("status_diagnosis").attach(result)["diagnosis"]
        self.assertEqual("attribution-phase", diagnosis["operation"])
        self.assertEqual("observe", diagnosis["next_action"])
        self.assertEqual(check_observation, diagnosis["evidence"]["failed_check_observation"])
        self.assertEqual({"used": 1, "limit": 2, "remaining": 1}, diagnosis["evidence"]["failed_check_budget"])
        self.assertNotIn("technical_retries", diagnosis["budgets"])
        self.assertEqual({"used": 1, "limit": 2, "remaining": 1}, diagnosis["budgets"]["failed_check_technical_retries"])

    def test_invalid_failed_check_budget_is_not_reported_as_an_exact_counter(self):
        diagnosis = schedule.load("status_diagnosis")
        for value in ({"used": 1, "limit": 2, "remaining": 2},
                      {"used": True, "limit": 2, "remaining": 1}):
            with self.subTest(value=value):
                result = diagnosis.describe({"status": "uncertain", "failed_check_budget": value})
                self.assertNotIn("failed_check_technical_retries", result["budgets"])

    def test_attribution_uses_selected_failed_check_and_dispatch_marker(self):
        value = {"slice_schedules": {"api": {"path": "schedule"}},
                 "telemetry_policy": {"agent_slice_implementation_required": True}}
        check_observation = {"status": "finished", "result": {"exit_code": 1}}
        failed = {"status": "blocked", "phase_status": "failed", "phase_id": "check-phase",
                  "technical_retries_used": 1, "technical_retries_limit": 2, "observation": check_observation}
        recorded = []
        def advance(*args, **kwargs):
            self.assertEqual("check-phase", kwargs["selected_failed_phase_id"])
            kwargs["before_dispatch"]("api", "gates", "attribution-phase", "check-phase")
            return {"status": "running", "stage": "slice-check-attribution", "phase_id": "attribution-phase"}
        checker = type("Checker", (), {"advance": staticmethod(advance)})()
        with patch.object(schedule, "load", return_value=checker):
            schedule.attribute_sliced_failure(self.project, Path(self.contract), value, "api", "codex",
                str(self.executable), "gates", failed, before_dispatch=lambda *args, **kwargs: recorded.append((args, kwargs)))
        self.assertEqual([(("api", "gates", "attribution-phase", "check-phase", check_observation),
                           {"failed_check_budget": {"used": 1, "limit": 2, "remaining": 1}})], recorded)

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

    def test_partial_initialization_audits_with_original_policy_and_hash(self):
        value = {"repos": ["api", "service"], "initialize_all_repos": True}
        api_state = [(1, self.run / "api/state-1.json", {"status": "initialized"})]
        policy, digest = ((str(self.project), ("private",)),), "a" * 64
        with patch.object(schedule.workflow, "history", side_effect=[api_state, []]), \
             patch.object(schedule.workflow, "validate_history", side_effect=ValueError("changed contract")) as audit, \
             patch.object(schedule.setup, "advance") as setup_step:
            with self.assertRaisesRegex(ValueError, "changed contract"):
                schedule.initialize_missing(self.project, Path(self.contract), value, "codex", str(self.executable),
                                            self.now, inherited_policy=policy, expected_contract_sha256=digest)
        self.assertEqual({"inherited_policy": policy, "expected_sha256": digest}, audit.call_args.kwargs)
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
        with tempfile.TemporaryDirectory() as root:
            project = (Path(root) / "project").resolve()
            contract = project / "plans/.fix-runs/automatic/contract.json"
            contract.parent.mkdir(parents=True)
            contract.write_text("{}")
            recorded = {"status": "running", "contract_path": str(contract), "preparation_status": "prepared"}
            status_calls = []

            class FakeSupervisor:
                @staticmethod
                def status(path):
                    self.assertEqual(contract, path)
                    status_calls.append(path)
                    return {"status": "blocked", "reason": "A real gate failed"}

            with patch.object(bootstrap, "load", return_value=FakeSupervisor) as loader:
                result = bootstrap.controller_result(project, "fix", recorded, ())
                again = bootstrap.controller_result(project, "fix", recorded, ())
            self.assertEqual("blocked", again["status"])
            loader.assert_called_once_with("autonomous_supervisor")
            self.assertEqual([contract, contract], status_calls)
            self.assertEqual(("blocked", "A real gate failed", str(contract)),
                             (result["status"], result["reason"], result["contract_path"]))
            recorded["contract_path"] = str(Path(root) / "other/contract.json")
            invalid = bootstrap.controller_result(project, "fix", recorded, ())
            self.assertEqual("uncertain", invalid["status"])
            self.assertTrue(invalid["reconciliation_required"])
            self.assertIn("invalid controller contract", invalid["reason"])

    def test_auto_does_not_report_completion_when_final_evidence_is_stale(self):
        class FakeSupervisor:
            @staticmethod
            def status(path):
                return {"status": "completed"}

            class workflow:
                @staticmethod
                def contract(path, **kwargs):
                    return {"schema_version": 2}

            class schedule:
                @staticmethod
                def completion_status(path, value, **kwargs):
                    raise ValueError("Completion source changed after certification")

        with tempfile.TemporaryDirectory() as root:
            project = (Path(root) / "project").resolve()
            contract = project / "plans/.fix-runs/automatic/contract.json"
            contract.parent.mkdir(parents=True)
            contract.write_text("{}")
            with patch.object(bootstrap, "load", return_value=FakeSupervisor):
                result = bootstrap.controller_result(project, "fix", {"contract_path": str(contract)}, ())
        self.assertEqual("uncertain", result["status"])
        self.assertTrue(result["reconciliation_required"])
        self.assertIn("source changed", result["reason"])


if __name__ == "__main__":
    unittest.main()
