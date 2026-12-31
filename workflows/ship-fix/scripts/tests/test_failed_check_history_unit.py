"""Failed-check reservations cannot exempt unrelated historical events."""

import importlib.util
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from lifecycle_context import workflow
from lifecycle_context import workflow as actual_workflow


spec = importlib.util.spec_from_file_location("ship_test_failed_check_history",
    Path(__file__).resolve().parents[2] / "lib" / "repo_history.py")
history = importlib.util.module_from_spec(spec)
spec.loader.exec_module(history)
spec = importlib.util.spec_from_file_location("ship_test_failed_check_reservation",
    Path(__file__).resolve().parents[2] / "lib" / "slice_failed_check_reservation.py")
reservation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reservation)
spec = importlib.util.spec_from_file_location("ship_test_failed_check_authorization",
    Path(__file__).resolve().parents[2] / "lib" / "slice_failed_check_authorization.py")
authorization = importlib.util.module_from_spec(spec)
spec.loader.exec_module(authorization)
spec = importlib.util.spec_from_file_location("ship_test_failed_check_retry",
    Path(__file__).resolve().parents[2] / "lib" / "slice_failed_check_retry.py")
retry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retry)
dispatch = reservation.load("slice_failed_check_dispatch")


def require(condition, message):
    if not condition:
        raise ValueError(message)


class FailedCheckHistoryTests(unittest.TestCase):
    def test_returned_check_does_not_authorize_another_writer_while_group_is_live(self):
        contract = Path("/run/contract.json")
        operations = contract.parent / "operations"
        start = operations / "direct-check-1-start.json"
        end = operations / "direct-check-1-end.json"
        files = {str(start): {"schema_version": 1, "id": "direct-check-1", "run_id": "run", "repo": "repo",
                              "origin": {"operation_id": "still-running"}},
                 str(end): {"schema_version": 1, "id": "direct-check-1", "start_sha256": "sha", "status": "returned"}}
        access = SimpleNamespace(guard_path=lambda *_: None, guarded_resolve=lambda path, value: Path(path),
            guarded_exists=lambda path, value: Path(path) == operations or str(path) in files,
            guarded_names=lambda *_: [start.name], require=require)
        journal = SimpleNamespace(read=lambda path: (files[str(path)], "sha"))
        checker = SimpleNamespace(confirmed_exit=lambda *_args, **_kwargs: False)
        with patch.object(reservation, "load", return_value=checker):
            with self.assertRaisesRegex(ValueError, "bound direct check is not settled"):
                reservation._require_settled_writers(contract, {"run_id": "run"}, "repo", workflow=access,
                                                      journal=journal, agent=object(), expected_hashes=None)
        files[str(start)].pop("origin")
        with self.assertRaisesRegex(ValueError, "unbound operation requires reconciliation"):
            reservation._require_settled_writers(contract, {"run_id": "run"}, "repo", workflow=access,
                                                  journal=journal, agent=object(), expected_hashes=None)

    def test_dependency_gate_reservation_does_not_replay_inherited_agent_operation(self):
        names = ("applied_findings", "audit_agent_implementation", "audit_agent_repair", "audit_agent_gate_repair",
                 "audit_agent_review", "audit_agent_assessment", "audit_agent_matrix_refresh", "audit_autonomy_scope",
                 "audit_non_git_inventory", "audit_git_worktree_inventory", "audit_static_preflight", "bound",
                 "check_event_seals", "event_manifest", "guarded_load", "slice_repair_recovery",
                 "slice_plan_gap_recovery", "slice_failed_check_recovery", "validate_repo_finding_freshness",
                 "validate_repo_partial_retry")
        access = SimpleNamespace(**{name: Mock() for name in names}, require=require)
        prior_path, gate_path = Path("/run/state-2"), Path("/run/state-3")
        prior = {"status": "implemented", "slice_failed_check_reservation": {"path": "/auth"}, "artifact_hashes": {}}
        gate = {**prior, "slice_gate_reservation": {"path": "/failure"}}
        events = [(2, prior_path, prior), (3, gate_path, gate)]
        history.audit_recovery_seals("/run/contract.json", {}, "repo", events, access=access,
                                     registration_states={str(prior_path)})
        access.audit_agent_implementation.assert_not_called()
        access.audit_agent_gate_repair.assert_not_called()

    def test_dependency_gate_reservation_counts_once_without_replaying_prior_state(self):
        access = SimpleNamespace(absolute_file=Mock(), accept_review_findings=Mock(return_value="/review"), audit_review_deferral=Mock(),
            guarded_load=Mock(), manifest=Mock(), prior_lifecycle_event=Mock(), recorded_binding_recheck=lambda *_args, **_kwargs: False,
            require=require, sha=Mock(return_value="sha"))
        for status in ("implemented", "edited-unverified", "reviewed", "reviewed-with-findings"):
            with self.subTest(status=status):
                initial_gate = 1 if status == "edited-unverified" else 0
                initial_round = 1 if status == "reviewed" else 0
                base = {"status": status, "gate_fix_count": initial_gate, "review_fix_count": 0,
                        "latest_review_round": initial_round}
                if status == "edited-unverified":
                    base["action"] = "gate-fix"
                if status == "reviewed-with-findings":
                    base["artifact_hashes"] = {"/review": "sha"}
                    base["source_manifest"] = "/source"
                failed = {**base, "gate_fix_count": initial_gate + 1,
                          "slice_failed_check_reservation": {"path": "/auth", "sha256": "sha"}}
                gate = {**failed, "gate_fix_count": initial_gate + 2,
                        "slice_gate_reservation": {"path": "/failure", "sha256": "sha"}}
                events = [(1, Path("/run/state-1"), base), (2, Path("/run/state-2"), failed),
                          (3, Path("/run/state-3"), gate)]
                audit = lambda: history.audit_transition_counters("/run/contract.json", {}, "repo", events, set(),
                    access=access, state=SimpleNamespace(), transitions={status: set()}, terminal=set(), review_limit=3)
                self.assertEqual(initial_gate + 2, audit())
                gate["gate_fix_count"] += 1
                with self.assertRaisesRegex(ValueError, "gate-fix counter"):
                    audit()

    def test_exhausted_failed_check_author_reports_validated_attempts_and_evidence(self):
        value = {"autonomy": {"technical_retries": 2}}
        access = SimpleNamespace(contract=lambda path: value, require=require, guard_path=Mock(),
                                 guarded_exists=Mock(return_value=True), guarded_sha=Mock(return_value="a" * 64),
                                 guarded_names=Mock(return_value=[]))
        phase = SimpleNamespace(agent_operation=object())
        implementation = SimpleNamespace(workflow=access, phase=phase, journal=object())
        reserved = {"authorization": {"write_scopes": {"a": ["a.txt"]}, "previous_state_sha256": "b" * 64}}
        checkpoint = SimpleNamespace(verify_historical=Mock(return_value={}))
        retirement = SimpleNamespace(paths=lambda contract, identifier: (
            Path("/run/operations") / (identifier + "-retired.json"),
            Path("/run/operations") / (identifier + "-worker-stderr")),
            validate=Mock(side_effect=lambda *args, **kwargs: ["/run/" + args[4] + "-evidence"]))
        modules = {"autonomous_implementation": implementation,
                   "slice_failed_check_reservation": SimpleNamespace(pending=Mock(return_value=reserved)),
                   "slice_failed_check_checkpoint": checkpoint,
                   "slice_plan_gap_preintent": retirement, "slice_failed_check_retry": retry}
        evidence = sorted("/run/" + retry.identifier("a" * 64, attempt) + "-evidence" for attempt in range(3))
        prior = {"sealed_paths": evidence, "technical_used": 2, "technical_remaining": 0}
        with patch.object(dispatch, "load", side_effect=modules.__getitem__), \
             patch.object(retry, "validate_prior", return_value=prior) as audit:
            result = dispatch.advance("/project", "/run/contract.json", "repo", "a", "codex", "/host",
                                      verify_models=False)
        self.assertEqual(("blocked", "slice-check-repair", "repo", "a", "pre-intent"),
                         tuple(result[key] for key in ("status", "stage", "repo", "slice_id", "failure")))
        self.assertEqual((2, 2, "inspect-evidence"),
                         (result["technical_retries_used"], result["technical_retries_limit"], result["next_action"]))
        self.assertTrue(result["diagnostic_path"].endswith("-retry-2-worker-stderr"))
        self.assertEqual(evidence, result["evidence_paths"]["supporting"])
        self.assertEqual(3, audit.call_args.args[7])
        self.assertTrue(audit.call_args.kwargs["allow_exhausted"])
        audit.assert_called_once()
        retirement.validate.assert_not_called()

        access.guarded_names.return_value = ["auto-slice-failed-check-" + "a" * 64 + "-retry-3-worker-request.json"]
        with patch.object(dispatch, "load", side_effect=modules.__getitem__), \
             patch.object(retry, "validate_prior"):
            result = dispatch.advance("/project", "/run/contract.json", "repo", "a", "codex", "/host",
                                      verify_models=False)
        self.assertEqual(("uncertain", "observe"), (result["status"], result["next_action"]))
        self.assertNotIn("technical_retries_used", result)

        access.guarded_names.return_value = []
        with patch.object(dispatch, "load", side_effect=modules.__getitem__), \
             patch.object(retry, "validate_prior", side_effect=BlockingIOError()):
            result = dispatch.advance("/project", "/run/contract.json", "repo", "a", "codex", "/host",
                                      verify_models=False)
        self.assertEqual(("running", "observe"), (result["status"], result["next_action"]))
        self.assertNotIn("technical_retries_used", result)

        value["autonomy"]["technical_retries"] = 0
        initial = {"sealed_paths": ["/run/initial-evidence"], "technical_used": 0, "technical_remaining": 0}
        with patch.object(dispatch, "load", side_effect=modules.__getitem__), \
             patch.object(retry, "validate_prior", return_value=initial) as audit:
            result = dispatch.advance("/project", "/run/contract.json", "repo", "a", "codex", "/host",
                                      verify_models=False)
        self.assertEqual(("blocked", 0, 0), (result["status"], result["technical_retries_used"],
                                            result["technical_retries_limit"]))
        self.assertEqual(1, audit.call_args.args[7])
        self.assertTrue(audit.call_args.kwargs["allow_exhausted"])

    def test_failed_check_author_observation_uses_effective_read_policy(self):
        policy = (("/project", ("private",)),)
        value = {"autonomy": {"technical_retries": 1}}
        access = SimpleNamespace(contract=lambda path: value, require=require, guard_path=Mock(),
            guarded_exists=lambda path, value: not str(path).endswith("-retired.json"),
            guarded_sha=Mock(return_value="a" * 64), guarded_names=Mock(return_value=[]), read_policy=lambda value: policy)
        agent = SimpleNamespace(inspect=Mock(return_value={"status": "running"}))
        phase = SimpleNamespace(agent_operation=agent,
                                artifact_exists=lambda path: str(path).endswith("-task.json"))
        implementation = SimpleNamespace(workflow=access, phase=phase, journal=object())
        reserved = {"authorization": {"write_scopes": {"a": ["a.txt"]}, "previous_state_sha256": "b" * 64}}
        retirement = SimpleNamespace(paths=lambda contract, identifier: (
            Path("/run/operations") / (identifier + "-retired.json"),))
        modules = {"autonomous_implementation": implementation,
                   "slice_failed_check_reservation": SimpleNamespace(pending=Mock(return_value=reserved)),
                   "slice_failed_check_checkpoint": SimpleNamespace(verify_historical=Mock(return_value={})),
                   "slice_plan_gap_preintent": retirement, "slice_failed_check_retry": retry}
        with patch.object(dispatch, "load", side_effect=modules.__getitem__):
            result = dispatch.advance("/project", "/run/contract.json", "repo", "a", "codex", "/host",
                                      verify_models=False)
        self.assertEqual("running", result["status"])
        self.assertEqual(policy, agent.inspect.call_args.kwargs["read_policy"]({}))

    def test_exhausted_chain_audit_does_not_authorize_an_extra_retry(self):
        value = {"autonomy": {"technical_retries": 2}}
        access = SimpleNamespace(require=require, guarded_sha=Mock(return_value="sha"),
                                 manifest=Mock(side_effect=ValueError("audit reached")))
        args = (Path("/run/contract.json"), value, "repo", "a", Path("/run/checkpoint"), "sha",
                {"start_manifest": "/run/source"}, 3)
        with self.assertRaisesRegex(ValueError, "technical retry budget exceeded"):
            retry.validate_prior(*args, workflow=access, journal=object(), agent=object())
        with self.assertRaisesRegex(ValueError, "audit reached"):
            retry.validate_prior(*args, workflow=access, journal=object(), agent=object(), allow_exhausted=True)

    def test_retirement_observation_uses_effective_read_policy(self):
        policy = (("/project", ("private",)),)
        preintent = reservation.load("slice_plan_gap_preintent")
        access = SimpleNamespace(guard_path=Mock(), read_policy=lambda value: policy)
        journal = SimpleNamespace(read=Mock(return_value=({}, "sha")))
        agent = SimpleNamespace(inspect=Mock(return_value={"status": "absent"}))
        with patch.object(preintent, "decision", return_value={}), \
             patch.object(preintent.retirement, "binding_paths", return_value=[]):
            preintent.validate(Path("/run/contract.json"), {}, "repo", "a", "author", Path("/run/checkpoint"),
                               "sha", workflow=access, journal=journal, agent=agent)
        self.assertEqual(policy, agent.inspect.call_args.kwargs["read_policy"]({}))

    def test_strict_slice_audit_replays_failed_check_author_proof(self):
        value = {"telemetry_policy": {"agent_slice_implementation_required": True}}
        previous = {"status": "accepted"}
        event = {"status": "edited-unverified", "action": "integration-fix", "integration_path": "/checkpoint",
                 "artifact_hashes": {"/proof": "sealed"}}
        events = [(1, Path("/old"), previous), (2, Path("/new"), event)]
        documents = {"/checkpoint": {"authorization_path": "/auth"},
                     "/auth": {"kind": "autonomous-slice-failed-check-v2"}}
        with patch.object(workflow, "absolute_file", side_effect=lambda path, value: path), \
             patch.object(workflow, "guarded_load", side_effect=lambda path, value: documents[str(path)]), \
             patch.object(workflow, "guarded_sha", return_value="sealed"), \
             patch.object(workflow, "event_manifest", return_value={}), \
             patch.object(workflow, "slice_failed_check_proof", return_value=["/proof"]) as proof:
            workflow.audit_slice_repair("/run/contract.json", value, "repo", "slice", events, 1)
            proof.assert_called_once()
            event["artifact_hashes"]["/proof"] = "different"
            with self.assertRaisesRegex(ValueError, "evidence is not sealed"):
                workflow.audit_slice_repair("/run/contract.json", value, "repo", "slice", events, 1)
            proof.side_effect = ValueError("retired attempt has late intent")
            with self.assertRaisesRegex(ValueError, "late intent"):
                workflow.audit_slice_repair("/run/contract.json", value, "repo", "slice", events, 1)

    def test_retired_failed_check_operation_cannot_dispatch_again(self):
        journal = reservation.load("operation_journal")
        identifier = "auto-slice-failed-check-" + "a" * 64
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            marker = root / (identifier + "-slice-gap-retired.json")
            marker.write_text("{}")
            with journal.open_directory(root) as parent:
                with self.assertRaisesRegex(ValueError, "already been retired"):
                    journal.require_not_retired(parent, identifier)

    def test_retry_requires_unchanged_full_source_before_dispatch_and_in_history(self):
        prior = {"full_source": {"files": {"a": "original", "outside": "original"}}}
        current = {"files": {"a": "original", "outside": "changed"}}
        fake = SimpleNamespace(require=require, repo_read_excludes=lambda *_: (),
            state=SimpleNamespace(same_source=lambda left, right, _: left == right),
            capture_non_git_inventory=lambda *args, **kwargs: current)
        with patch.object(retry, "full_source", return_value=(current, ["/inventory"], False)):
            with self.assertRaisesRegex(ValueError, "source changed after the retired attempt"):
                retry.verify_retry_start(Path("/run/contract.json"), {}, "repo", "slice", "phase", "sha", {}, prior,
                                         workflow=fake, live=False)
        with patch.object(retry, "full_source", return_value=(prior["full_source"], ["/inventory"], False)):
            self.assertEqual(["/inventory"], retry.verify_retry_start(
                Path("/run/contract.json"), {}, "repo", "slice", "phase", "sha", {}, prior, workflow=fake, live=False))
            with self.assertRaisesRegex(ValueError, "source changed before retry dispatch"):
                retry.verify_retry_start(Path("/run/contract.json"), {}, "repo", "slice", "phase", "sha", {}, prior,
                                         workflow=fake, live=True)

    def test_history_refuses_effective_exclusions_before_loading_authorization(self):
        value = {"autonomy": {}, "telemetry_policy": {"agent_slice_implementation_required": True},
                 "_read_policy": (("/repo", ("private",)),)}
        previous = {"status": "implemented"}
        event = {**previous, "slice_failed_check_reservation": {"path": "/auth", "sha256": "hash"}}
        events = [(1, Path("/run/state-1.json"), previous), (2, Path("/run/state-2.json"), event)]
        with patch.object(workflow, "guarded_resolve", side_effect=lambda path, _: Path(path)), \
             patch.object(workflow, "_load_internal") as loader:
            with self.assertRaisesRegex(ValueError, "cannot yet audit inherited read exclusions"):
                workflow.check_gate_budget_event(events, 1, ("/run/contract.json", "hash"),
                                                 SimpleNamespace(value=value, repo="repo"), None)
            loader.assert_not_called()

    def test_inherited_policy_refuses_authorization_before_loading_helpers(self):
        with patch.object(authorization, "load") as loader:
            with self.assertRaisesRegex(ValueError, "cannot yet audit inherited read exclusions"):
                authorization.verify_historical("/run/contract.json", "repo", "/evidence", "hash",
                                                inherited_policy=(("/repo", ("private",)),))
            loader.assert_not_called()

    def test_reservation_requires_the_same_policy_as_history_audit(self):
        eligible = {"autonomy": {}, "telemetry_policy": {"agent_slice_implementation_required": True}}
        reservation.require_eligible(eligible, workflow=SimpleNamespace(require=require))
        for value in ({**eligible, "from_review": True}, {"autonomy": {}, "telemetry_policy": {}},
                      {"telemetry_policy": {"agent_slice_implementation_required": True}}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                reservation.require_eligible(value, workflow=SimpleNamespace(require=require))

    def test_retired_writers_use_stage_specific_evidence_and_live_validation(self):
        workflow = SimpleNamespace(guard_path=Mock(), guarded_exists=Mock(return_value=True),
                                   guarded_load=Mock(side_effect=[{"authorization_path": "/auth"},
                                                                  {"kind": "autonomous-slice-plan-gap-v1"},
                                                                  {"authorization_path": "/auth"},
                                                                  {"kind": "autonomous-slice-failed-check-v2"}]))
        journal, agent = object(), object()
        cases = [({"phase": "implement", "slice_id": "a"}, "slice_author_preintent"),
                 ({"phase": "implement", "previous_state_path": "/s"}, "author_preintent_retry"),
                 ({"phase": "review-fix", "slice_id": "a", "action": "integration-fix",
                   "integration_checkpoint_path": "/checkpoint", "integration_checkpoint_sha256": "sha"},
                  "slice_plan_gap_preintent"),
                 ({"phase": "review-fix", "slice_id": "a", "action": "integration-fix",
                   "integration_checkpoint_path": "/checkpoint", "integration_checkpoint_sha256": "sha"},
                  "slice_plan_gap_preintent"),
                 ({"phase": "review-fix", "action": "plan-gap", "previous_state_path": "/s"}, "gate_author_preintent"),
                 ({"phase": "review-fix", "slice_id": "a", "previous_state_path": "/s"}, "slice_repair_preintent"),
                 ({"phase": "review-fix", "previous_state_path": "/s"}, "repair_preintent_retry"),
                 ({"phase": "gate-fix", "slice_id": "a", "previous_state_path": "/s",
                   "gate_reservation_state_path": "/r"}, "slice_gate_preintent"),
                 ({"phase": "gate-fix", "previous_state_path": "/s"}, "gate_author_preintent")]
        for start, expected in cases:
            module = SimpleNamespace(paths=Mock(return_value=(Path("/retired"),)), validate=Mock())
            with self.subTest(start=start), patch.object(reservation, "load", return_value=module) as loader:
                self.assertTrue(reservation.retired_writer(Path("/run/contract.json"), {}, "repo", start, "id",
                                                           workflow=workflow, journal=journal, agent=agent))
                loader.assert_called_once_with(expected)
                self.assertEqual({"workflow": workflow, "journal": journal, "agent": agent, "live": True},
                                 module.validate.call_args.kwargs)

    def test_historical_settlement_ignores_later_writers_and_requires_sealed_retirement(self):
        root = Path("/run")
        telemetry = root / "telemetry"
        start = telemetry / "old-start.json"
        end = telemetry / "old-end.json"
        later = telemetry / "new-start.json"
        marker = root / "operations" / "old-retired.json"
        files = {str(start): {"event": "phase-start", "phase": "implement", "phase_id": "old", "repo": "repo", "at": "01"},
                 str(end): {"event": "phase-end", "at": "03"},
                 str(later): {"event": "phase-start", "phase": "implement", "phase_id": "new", "repo": "repo", "at": "03"},
                 str(marker): {"phase_id": "old"}}
        access = SimpleNamespace(guard_path=lambda *_: None, guarded_resolve=lambda path, value: Path(path),
            guarded_exists=lambda path, value: Path(path) == telemetry or str(path) in files,
            guarded_names=lambda *_: [start.name, later.name], guarded_sha=lambda *_: "sha",
            timestamp=lambda value: value, require=require)
        journal = SimpleNamespace(read=lambda path: (files[str(path)], "sha"))
        with patch.object(reservation, "retired_writer", return_value=[str(start), str(marker)]) as retired:
            args = (root / "contract.json", {"run_id": "run"}, "repo")
            options = {"workflow": access, "journal": journal, "agent": object(), "as_of": "02"}
            observed = reservation._require_settled_writers(*args, **options,
                expected_hashes={str(start): "sha", str(marker): "sha"})
            self.assertEqual(sorted([str(start), str(marker)]), observed)
            self.assertFalse(retired.call_args.kwargs["live"])
            with self.assertRaisesRegex(ValueError, "retirement was not sealed"):
                reservation._require_settled_writers(*args, **options, expected_hashes={})
            files[str(start)]["at"] = "03"
            self.assertEqual([], reservation._require_settled_writers(*args, **options, expected_hashes={}))

    def test_historical_direct_check_uses_only_results_sealed_at_reservation(self):
        root = Path("/run")
        operations = root / "operations"
        start = operations / "direct-check-old-start.json"
        origin = {"kind": "gate", "operation_id": "gate", "process_path": str(operations / "gate-process.json"),
                  "process_sha256": "sha"}
        process_end = operations / "gate-process-end.json"
        files = {str(start): {"schema_version": 1, "id": "direct-check-old", "run_id": "run", "repo": "repo",
                              "at": "01", "origin": origin},
                 str(operations / "direct-check-old-end.json"): {"at": "03"},
                 str(operations / "gate-process.json"): {"schema_version": 1, "id": "gate", "group": 42},
                 str(process_end): {"schema_version": 1, "id": "gate", "group": 42, "start_sha256": "sha",
                                    "stdout_sha256": "sha", "stderr_sha256": "sha", "observed_at": "01"},
                 str(operations / "gate-result.json"): {"later": True}}
        names = [str(start), *(str(operations / ("gate" + suffix)) for suffix in
                 ("-gate-task.json", "-intent.json", "-process.json", "-process-end.json", "-stdout", "-stderr"))]
        access = SimpleNamespace(guard_path=lambda *_: None, guarded_resolve=lambda path, value: Path(path),
            guarded_exists=lambda path, value: Path(path) == operations or str(path) in files,
            guarded_names=lambda *_: [start.name], guarded_sha=lambda *_: "sha",
            timestamp=lambda value: value, require=require)
        journal = SimpleNamespace(read=lambda path: (files[str(path)], "sha"))
        checker = SimpleNamespace(confirmed_exit=lambda *_args, **_kwargs: True)
        with patch.object(reservation, "load", return_value=checker):
            args = (root / "contract.json", {"run_id": "run"}, "repo")
            options = {"workflow": access, "journal": journal, "agent": object(), "as_of": "02"}
            self.assertEqual(sorted(names), reservation._require_settled_writers(*args, **options,
                                                                                expected_hashes=dict.fromkeys(names, "sha")))
            files[str(process_end)]["observed_at"] = "03"
            with self.assertRaisesRegex(ValueError, "exited after reservation"):
                reservation._require_settled_writers(*args, **options, expected_hashes=dict.fromkeys(names, "sha"))

    def test_manual_end_cannot_prove_author_process_exit(self):
        root = Path("/run")
        start = {"event": "phase-start", "phase": "review-fix", "phase_id": "manual", "repo": "repo"}
        end = {"event": "phase-end", "phase": "review-fix", "phase_id": "manual", "repo": "repo",
               "status": "passed", "start_sha256": "start-hash"}
        files = {str(root / "telemetry" / "manual-start.json"): start,
                 str(root / "telemetry" / "manual-end.json"): end}
        workflow = SimpleNamespace(state=actual_workflow.state, guard_path=Mock(), read_policy=lambda value: (), guarded_exists=lambda path, value: str(path) in files
                                   or str(path) == str(root / "telemetry"),
                                   guarded_names=lambda path, value: ["manual-start.json"],
                                   guarded_resolve=lambda path, value: path,
                                   guarded_load=lambda path, value: files[str(path)],
                                   guarded_sha=lambda path, value: "start-hash", require=require)
        agent = SimpleNamespace(inspect=Mock())
        journal = SimpleNamespace(read=lambda path: (files[str(path)], "start-hash"))
        for policy in ({}, {"agent_repair_required": True}):
            with self.subTest(policy=policy), self.assertRaisesRegex(ValueError, "without a bound operation"):
                reservation.require_settled_writers(root / "contract.json", {"telemetry_policy": policy}, "repo",
                                                     workflow=workflow, journal=journal, agent=agent)
        agent.inspect.assert_not_called()

    def test_settlement_can_read_a_permitted_symlinked_run(self):
        journal = reservation.load("operation_journal")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            real = root / "real"
            telemetry = real / "telemetry"
            telemetry.mkdir(parents=True)
            alias = root / "alias"
            alias.symlink_to(real, target_is_directory=True)
            start = telemetry / "manual-start.json"
            journal.publish(start, {"event": "phase-start", "phase": "review-fix", "phase_id": "manual", "repo": "repo"})
            journal.publish(telemetry / "manual-end.json", {"event": "phase-end", "phase": "review-fix",
                "phase_id": "manual", "repo": "repo", "start_sha256": journal.read(start)[1]})
            access = SimpleNamespace(state=actual_workflow.state, guard_path=Mock(), read_policy=lambda value: (), guarded_exists=lambda path, value: Path(path).exists(),
                guarded_names=lambda path, value: [item.name for item in Path(path).iterdir()],
                guarded_resolve=lambda path, value: Path(path).resolve(), require=require)
            with self.assertRaisesRegex(ValueError, "without a bound operation"):
                reservation.require_settled_writers(alias / "contract.json", {}, "repo",
                    workflow=access, journal=journal, agent=SimpleNamespace())

    def test_budget_grant_cannot_inject_reservation_into_ready_state(self):
        names = ("absolute_file", "accept_review_findings", "audit_review_deferral", "guarded_load", "manifest",
                 "prior_lifecycle_event", "recorded_binding_recheck", "sha")
        access = SimpleNamespace(**{name: Mock() for name in names}, require=require)
        access.recorded_binding_recheck.return_value = False
        state = SimpleNamespace(timestamp=Mock())
        first = {"status": "ready", "at": "before"}
        second = {"status": "ready", "at": "after", "budget_grant_applied": True,
                  "slice_failed_check_reservation": {"path": "forged", "sha256": "forged"}}
        events = [(1, Path("/run/state-1.json"), first), (2, Path("/run/state-2.json"), second)]
        with self.assertRaisesRegex(ValueError, "Invalid failed-check reservation transition"):
            history.audit_transition_counters("/run/contract.json", {}, "repo", events, set(), access=access,
                state=state, transitions={"ready": set()}, terminal=set(), review_limit=3)

    def test_unrelated_same_state_event_is_not_exempt_from_operation_audit(self):
        names = ("applied_findings", "bound", "check_event_seals", "event_manifest", "slice_repair_recovery",
                 "slice_plan_gap_recovery", "validate_repo_finding_freshness", "validate_repo_partial_retry",
                 "audit_static_preflight", "audit_agent_implementation", "audit_agent_repair", "audit_agent_gate_repair",
                 "audit_agent_review", "audit_agent_assessment", "audit_agent_matrix_refresh", "audit_autonomy_scope",
                 "audit_non_git_inventory", "audit_git_worktree_inventory")
        access = SimpleNamespace(**{name: Mock() for name in names}, require=require)
        first = {"status": "ready", "artifact_hashes": {}}
        second = {"status": "ready", "artifact_hashes": {}, "budget_grant_applied": True,
                  "slice_failed_check_reservation": {"path": "forged", "sha256": "forged"}}
        events = [(1, Path("/run/state-1.json"), first), (2, Path("/run/state-2.json"), second)]
        history.audit_recovery_seals("/run/contract.json", {}, "repo", events, access=access)
        self.assertEqual(2, access.audit_agent_review.call_count)
        self.assertEqual(2, access.audit_autonomy_scope.call_count)


if __name__ == "__main__":
    unittest.main()
