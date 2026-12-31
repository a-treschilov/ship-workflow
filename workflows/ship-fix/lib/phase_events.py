"""Validate and publish telemetry phase boundaries for lifecycle operations."""

from datetime import datetime, timedelta, timezone
import importlib.util
import os
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any, Callable, NamedTuple


class PhaseAccess(NamedTuple):
    bound: Callable[..., Any]
    check_related_budgets: Callable[..., Any]
    checked_slice_schedule: Callable[..., Any]
    contract: Callable[..., Any]
    event_manifest: Callable[..., Any]
    fresh: Callable[..., Any]
    history: Callable[..., Any]
    manifest: Callable[..., Any]
    pending_repo_recovery: Callable[..., Any]
    pending_slice_repo_recovery: Callable[..., Any]
    pending_slice_plan_gap: Callable[..., Any]
    pending_slice_failed_check: Callable[..., Any]
    repo_retry_dependency_snapshots: Callable[..., Any]
    repo_retry_evidence_context: Callable[..., Any]
    require_unreserved: Callable[..., Any]
    review_fix_next: Callable[..., Any]
    seal_files: Callable[..., Any]
    scope_input: Callable[..., Any]
    slice_capture_paths: Callable[..., Any]
    timestamp: Callable[..., Any]
    validate_history: Callable[..., Any]
    guarded_load: Callable[..., Any]
    guarded_names: Callable[..., Any]
    guarded_sha: Callable[..., Any]
    guarded_exists: Callable[..., Any]


class PhaseRecorder:
    """Bind phase telemetry to the current run, author and source observations."""

    def __init__(self, state, artifacts, slicer, version, end_reasons, access, journal, handoffs, boundary):
        self.state = state
        self.artifacts = artifacts
        self.slicer = slicer
        self.version = version
        self.end_reasons = end_reasons
        self.access = access
        self.journal = journal
        self.handoffs = handoffs
        self.boundary = boundary

    def require_reserved_slice_phase(self, contract_path, value, repo, record, reserved):
        """Permit only phases bound to the current failed-check checkpoint."""
        slice_id = record.get("slice_id")
        phase, action = record.get("phase"), record.get("action")
        allowed = (phase in {"static-check", "pre-review", "review"}
                   or phase == "review-fix" and action in {"integration-fix", "review-fix"}
                   or phase == "gate-fix" and action == "gate-fix")
        self.state.require(record.get("repo") == repo and allowed
                           and slice_id in reserved["authorization"].get("execution_order", []),
                           "A failed-check repair reserves this repository")
        # The checkpoint's historical verifier still imports transitive helpers
        # without propagating read exclusions. Do not bypass that boundary.
        effective = self.access.contract(str(contract_path))
        self.state.require(not self.artifacts.read_policy(value) and not self.artifacts.read_policy(effective),
                           "Failed-check phase with read exclusions requires reconciliation")
        rows = self.access.history(Path(contract_path).parent / repo / "slices" / slice_id, value)
        self.state.require(bool(rows), "Reserved failed-check slice has no state")
        latest = rows[-1][2]
        checkpoint = record.get("integration_checkpoint_path")
        if checkpoint is None:
            checkpoint = str(Path(contract_path).parent / repo / "failed-check-checkpoints" /
                             reserved["authorization"]["previous_state_sha256"] / (slice_id + ".json"))
        checkpoint_sha = self.access.guarded_sha(checkpoint, value)
        if record.get("integration_checkpoint_path") is not None:
            self.state.require(checkpoint_sha == record.get("integration_checkpoint_sha256"),
                               "Failed-check phase checkpoint changed")
        workflow_path = Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py"
        checkpoint_path = Path(__file__).with_name("slice_failed_check_checkpoint.py")
        for path in (workflow_path, checkpoint_path):
            self.artifacts.guard_path(path, value)
        spec = importlib.util.spec_from_file_location("ship_reserved_phase_workflow", workflow_path)
        workflow = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(workflow)
        spec = importlib.util.spec_from_file_location("ship_reserved_phase_checkpoint", checkpoint_path)
        verifier = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(verifier)
        bound = verifier.verify_historical(contract_path, repo, slice_id, checkpoint, checkpoint_sha, workflow=workflow)
        self.state.require(bound.get("reservation_path") == reserved["path"]
                           and bound.get("reservation_sha256") == reserved["sha256"]
                           and bound.get("authorization_path") == reserved["reference"]["path"]
                           and bound.get("authorization_sha256") == reserved["reference"]["sha256"],
                           "Integration phase differs from the reserved failed check")
        if phase == "review-fix":
            self.state.require((action != "integration-fix" or bound.get("mode") == "repair")
                               and bound.get("author_agent_id") == record.get("agent_id")
                               and (action != "review-fix" or latest.get("status") == "needs-fix"),
                               "Failed-check repair phase differs from its original author")
        if phase == "gate-fix":
            repo_rows = self.access.history(Path(contract_path).parent / repo, value)
            current = repo_rows[-1] if repo_rows else None
            gate = current[2].get("slice_gate_reservation") if current else None
            self.state.require(current is not None and str(current[1]) == record.get("gate_reservation_state_path")
                               and self.access.guarded_sha(current[1], value) == record.get("gate_reservation_state_sha256")
                               and isinstance(gate, dict) and gate.get("slice_id") == slice_id
                               and gate.get("slice_state_path") == record.get("previous_state_path") == str(rows[-1][1])
                               and gate.get("slice_state_sha256") == record.get("previous_state_sha256")
                               and self.access.guarded_sha(rows[-1][1], value) == record.get("previous_state_sha256")
                               and latest.get("status") in {"accepted", "edited-unverified"}
                               and latest.get("author_agent_id") == record.get("agent_id") == bound.get("author_agent_id")
                               and (latest.get("status") != "accepted" or bound.get("mode") == "dependency-recheck")
                               and (latest.get("status") == "accepted" or latest.get("integration_path") == checkpoint),
                               "Failed-check gate repair differs from its reserved author or state")

    def phase_from_record(self, contract_path, record, out, *, before_link=None, lock_deadline=None,
                          use_environment_session=True):
        value = self.access.contract(contract_path)
        state_hash = record.get("previous_state_sha256") if isinstance(record, dict) else None
        identifier = record.get("phase_id") if isinstance(record, dict) else None
        match = (re.fullmatch(re.escape("auto-review-" + state_hash) + r"-retry-([1-9][0-9]*)", identifier)
                 if isinstance(state_hash, str) and isinstance(identifier, str) else None)
        recovered = (match and record.get("event") == "phase-start" and record.get("phase") == "review"
                     and record.get("slice_id") is None and record.get("repo") in value.get("repos", [])
                     and int(match.group(1)) > (value.get("autonomy") or {}).get("technical_retries", 0))
        if not recovered:
            options = {"deadline": lock_deadline} if lock_deadline is not None else {}
            with self.boundary(contract_path, **options):
                return self._phase_from_record(contract_path, record, out, before_link=before_link,
                                               publication_deadline=lock_deadline,
                                               use_environment_session=use_environment_session)
        self.state.require(record.get("review_source_policy") == "bound",
                           "Recovered reviewer phase requires a bound source")
        contract_hash = self.access.guarded_sha(contract_path, value)
        library = Path(__file__).parent
        for name in ("operation_journal", "repo_handoffs"):
            self.artifacts.guard_path(library / (name + ".py"), value)
        adapter = SimpleNamespace(state=self.state, read_policy=self.artifacts.read_policy)
        self.artifacts.guard_path(Path("/tmp"), value)
        locks = self.handoffs.consumer_locks(value, record["repo"], workflow=adapter, journal=self.journal)
        for lock in locks:
            self.artifacts.guard_path(Path(lock["path"]), value)
        deadline = self.journal.autonomous_deadline(str(contract_path))
        wait_until = datetime.now(timezone.utc) + timedelta(seconds=1)
        if deadline is not None:
            wait_until = min(wait_until, deadline)
        if lock_deadline is not None:
            wait_until = min(wait_until, lock_deadline)
        descriptors = self.journal.acquire_repository_locks(locks, deadline=wait_until.isoformat())
        try:
            # Authors hold repository locks before entering the failed-check
            # boundary; preserve that order so their checks can finish.
            with self.boundary(contract_path, deadline=wait_until):
                self.state.require(self.access.guarded_sha(contract_path, value) == contract_hash,
                                   "Contract changed while acquiring recovered reviewer locks")
                return self._phase_from_record(contract_path, record, out, recovery_deadline=deadline,
                                               before_link=before_link, publication_deadline=lock_deadline,
                                               use_environment_session=use_environment_session)
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)

    def _phase_from_record(self, contract_path, record, out, *, recovery_deadline=None, before_link=None,
                           publication_deadline=None, use_environment_session=True):
        value = self.access.contract(contract_path)
        self.slicer.require_setup(self.state, Path(contract_path), value, self.artifacts.read_policy(value))
        self.state.require(isinstance(record, dict), "Telemetry request must be an object")
        if "tool_use_id" in record:
            self.state.text(record["tool_use_id"], "tool_use_id")
        self.state.require("checkpoint_sha256" not in record, "Checkpoint hash is generated by phase")
        self.state.require(
            "fix_amendment_sha256s" not in record and "fix_checker_state" not in record,
            "Checker bindings are generated by the helper",
        )
        self.state.require(
            "fix_checker_evidence_hashes" not in record,
            "Checker evidence bindings are generated by the helper",
        )
        self.state.require(
            "recovery_evidence_context" not in record,
            "Recovery evidence bindings are generated by the helper",
        )
        self.state.require(
            "recovery_evidence_observed_at" not in record,
            "Recovery observation time is generated by the helper",
        )
        self.state.require(
            "repo_recovery_dependencies" not in record,
            "Recovery dependency observations are generated by the helper",
        )
        self.state.require("agent_operation_artifact_hashes" not in record,
                           "Agent operation seals are generated by the helper")
        self.state.require("review_source" not in record, "Review source observations are generated by the helper")
        self.state.require("cross_repo_observation" not in record,
                           "Cross-repository observations are generated by the helper")
        self.state.require("slice_author_source" not in record,
                           "Slice author observations are generated by the helper")
        self.state.require("slice_author_git_source" not in record,
                           "Git slice author observations are generated by the helper")
        self.state.require("author_git_source" not in record,
                           "Git author observations are generated by the helper")
        self.state.require("writer_git_source" not in record and "writer_git_result" not in record,
                           "Git repair observations are generated by the helper")
        self.state.require("slice_author_retry" not in record,
                           "Slice author retry bindings are generated by the helper")
        self.state.require("slice_repair_source" not in record,
                           "Slice repair observations are generated by the helper")
        self.state.require("slice_integration_source" not in record,
                           "Slice integration observations are generated by the helper")
        self.state.require("slice_plan_gap_journal" not in record,
                           "Slice plan-gap journal observations are generated by the helper")
        self.state.require("slice_plan_gap_end_inventory" not in record,
                           "Slice plan-gap end inventory is generated by the helper")
        self.state.require("slice_failed_check_journal" not in record and "slice_failed_check_end_inventory" not in record,
                           "Failed-check observations are generated by the helper")
        self.state.require("slice_integration_inventory" not in record,
                           "Slice integration inventory is generated by the helper")
        self.state.require("slice_git_integration_inventory" not in record,
                           "Git slice integration inventory is generated by the helper")
        self.state.require((record.get("integration_checkpoint_path") is None
                            and record.get("integration_checkpoint_sha256") is None)
                           or (record.get("slice_id") is not None and
                               ((record.get("phase") == "review-fix" and record.get("action") == "integration-fix")
                                or (record.get("phase") == "static-check" and record.get("action") == "pre-review"))),
                           "Unexpected integration checkpoint")
        self.state.require(record.get("review_source_policy") is None
                           or (record.get("phase") in {"review", "checker", "matrix-refresh", "static-check"} and record["review_source_policy"] == "bound"),
                           "Invalid review source policy")
        if value.get("telemetry_policy", {}).get("agent_review_required") and record.get("phase") == "review":
            self.state.require(record.get("review_source_policy") == "bound",
                               "This contract requires a state-bound reviewer phase")
        if record.get("phase") == "matrix-refresh":
            self.state.require(value.get("workflow") == "fix" and value.get("autonomy") is not None
                               and record.get("review_source_policy") == "bound" and record.get("slice_id") is None,
                               "Matrix refresh requires an autonomous, source-bound fix repository")
        if record.get("phase") == "static-check":
            self.state.require(value.get("autonomy") is not None and record.get("review_source_policy") == "bound"
                               and record.get("action") in {"preflight", "pre-review", "gates"}
                               and (record.get("slice_id") is None or record.get("action") == "pre-review"),
                               "Static inspection requires an autonomous source-bound check stage")
            self.state.require((record.get("integration_checkpoint_path") is None) ==
                               (record.get("integration_checkpoint_sha256") is None),
                               "Static inspection checkpoint needs path and hash")
        self.state.require(record.get("agent_operation_path") is None or record.get("event") == "phase-end",
                           "Agent operation evidence requires a phase end")
        if (value.get("autonomy") is not None and record.get("phase") == "implement"
                and record.get("event") == "phase-start" and record.get("slice_id") is None):
            self.state.require(record.get("previous_state_path") and record.get("previous_state_sha256"),
                               "Autonomous implementation requires its ready-state binding")
        self.access.require_unreserved(value, contract_path, record.get("repo"))
        record.setdefault("run_id", value["run_id"])
        record.setdefault("workflow", value["workflow"])
        self.state.require(
            record.get("run_id") == value["run_id"] and record.get("workflow") == value["workflow"],
            "Wrong telemetry run/workflow",
        )
        self.state.require(record.get("event") in {"phase-start", "phase-end"}, "Invalid phase event")
        if record.get("event") == "phase-start":
            repos = value.get("repos", []) if record.get("repo") is None else [record.get("repo")]
            if all(repo in value.get("repos", []) for repo in repos):
                for repo in repos:
                    reserved = self.access.pending_slice_failed_check(contract_path, repo)
                    if reserved:
                        self.require_reserved_slice_phase(contract_path, value, repo, record, reserved)
        self.state.require(
            record.get("phase")
            in {
                "implement",
                "review-fix",
                "gate-fix",
                "review",
                "checker",
                "matrix-refresh",
                "static-check",
                "requirement-check",
                "gates",
                "preflight",
                "pre-review",
                "checkpoint-wait",
            },
            "Invalid phase",
        )
        identifier = record.get("phase_id")
        self.state.require(
            isinstance(identifier, str)
            and re.fullmatch(r"[A-Za-z0-9_.-]+", identifier)
            and identifier not in {".", ".."},
            "Invalid phase ID",
        )
        self.state.require(not identifier.startswith(self.slicer.PREFIX), "Reserved slicer phase ID")
        self.state.require(
            record.get("repo") in value["repos"] or record.get("repo") is None, "Unknown phase repo"
        )
        recovery_evidence = (
            record.get("recovery_phase_id") is not None or record.get("finding_id") is not None
        )
        if recovery_evidence:
            self.state.require(
                record.get("phase") in {"checker", "requirement-check"}
                and record.get("slice_id") is None
                and isinstance(record.get("recovery_phase_id"), str)
                and isinstance(record.get("finding_id"), str),
                "Recovery evidence needs a retry phase and finding",
            )
            record["at"] = datetime.now(timezone.utc).isoformat()
        self.access.timestamp(record.get("at"))
        explicit_session = record.get("session_id")
        if isinstance(explicit_session, str) and explicit_session:
            self.state.require(re.fullmatch(r"[A-Za-z0-9_-]+", explicit_session), "Invalid phase session_id")
            record["session_id"] = explicit_session
        else:
            env_session = (os.environ.get("CODEX_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")) if use_environment_session else None
            record["session_id"] = (
                env_session
                if isinstance(env_session, str) and re.fullmatch(r"[A-Za-z0-9_-]+", env_session)
                else ""
            )
        directory = Path(contract_path).parent / "telemetry"
        name = record["phase_id"] + ("-start.json" if record["event"] == "phase-start" else "-end.json")
        output = self.artifacts.guarded_resolve(Path(out).absolute(), value)
        self.state.require(output == self.artifacts.guarded_resolve((directory / name).absolute(), value),
                           "Invalid telemetry output path")
        if recovery_evidence:
            context = self.access.repo_retry_evidence_context(
                contract_path, value, record.get("repo"), record["recovery_phase_id"], record["finding_id"]
            )
            expected_kind = "static" if record["phase"] == "checker" else "empirical"
            self.state.require(
                context["verification_kind"] == expected_kind, "Recovery finding verification kind mismatch"
            )
            if record["event"] == "phase-end":
                recovery_start_path = self.artifacts.absolute_file(
                    directory / f"{identifier}-start.json", value
                )
                recovery_start = self.access.guarded_load(recovery_start_path, value)
                self.state.require(
                    recovery_start.get("recovery_evidence_context") == context
                    and recovery_start.get("recovery_phase_id") == record["recovery_phase_id"]
                    and recovery_start.get("finding_id") == record["finding_id"],
                    "Recovery evidence context changed during observation",
                )
                if record.get("status") == "passed":
                    checkpoint = self.artifacts.run_local_evidence_path(
                        record.get("checkpoint_path"),
                        Path(contract_path).parent,
                        value,
                        "Recovery evidence checkpoint",
                    )
                    record["checkpoint_sha256"] = self.access.guarded_sha(checkpoint, value)
            record["recovery_evidence_context"] = context
            record["recovery_evidence_observed_at"] = datetime.now(timezone.utc).isoformat()
        slice_id = record.get("slice_id")
        if slice_id is not None:
            self.state.relative_path(slice_id)
            self.state.require(
                record.get("repo") in value.get("slice_schedules", {}),
                "Slice telemetry requires a scheduled repo",
            )
            declaration = value["slice_schedules"][record["repo"]]
            schedule, _ = self.access.checked_slice_schedule(value, record["repo"], declaration.get("path"))
            self.state.require(
                any(item.get("id") == slice_id for item in schedule["slices"]), "Unknown telemetry slice"
            )
        repair = (
            value.get("telemetry_policy", {}).get("repair_phase_required", False)
            and record["phase"] in {"review-fix", "gate-fix"}
            and not value.get("from_review")
            and slice_id is None
        )
        continuation = None
        if repair and record["event"] == "phase-start" and record.get("repair_recovery_path"):
            candidate_path = self.artifacts.run_local_evidence_path(
                record["repair_recovery_path"],
                Path(contract_path).parent,
                value,
                "Repo partial repair recovery",
            )
            candidate = self.access.guarded_load(candidate_path, value)
            if candidate.get("kind") == "ship-repo-partial-retry-continuation-v1":
                prepared = self.access.review_fix_next(
                    contract_path,
                    record.get("repo"),
                    record.get("capsule_path"),
                    retry_phase_id=identifier,
                    failed_retry_phase_id=candidate.get("failed_phase_id"),
                )
                self.state.require(prepared.get("status") == "ready", str(prepared.get("blocker")))
                self.state.require(
                    candidate == prepared.get("recovery"), "Repo retry continuation declaration mismatch"
                )
                failed_end = self.access.guarded_load(
                    directory / f"{candidate['failed_phase_id']}-end.json", value
                )
                self.state.require(
                    self.access.timestamp(record["at"])
                    >= self.access.timestamp(failed_end["repair_source"]["observed_at"]),
                    "Retry continuation predates its predecessor",
                )
                continuation = candidate
                record["repo_recovery_dependencies"] = self.access.repo_retry_dependency_snapshots(
                    contract_path, value, record["repo"], candidate["finding_ids"]
                )
        if (
            record["event"] == "phase-start"
            and record["phase"] in {"implement", "review-fix", "gate-fix"}
            and record.get("repo") in value["repos"]
        ):
            reserved = self.access.pending_slice_repo_recovery(contract_path, record["repo"])
            gap_reserved = self.access.pending_slice_plan_gap(contract_path, record["repo"])
            self.state.require(not (reserved and gap_reserved), "Competing slice repair reservations")
            if gap_reserved:
                checkpoint = record.get("integration_checkpoint_path")
                if record.get("phase") == "review-fix" and record.get("action") == "review-fix" and record.get("slice_id"):
                    previous_path = record.get("previous_state_path")
                    self.state.require(isinstance(previous_path, str), "Slice repair predecessor is missing")
                    previous = self.access.guarded_load(previous_path, value)
                    self.state.require(previous.get("status") == "needs-fix" and previous.get("slice_id") == record["slice_id"]
                                       and previous.get("author_agent_id") == record.get("agent_id"),
                                       "Slice review repair differs from the reserved plan-gap author")
                    checkpoint = previous.get("integration_path")
                elif record.get("phase") == "gate-fix" and record.get("action") == "gate-fix" and record.get("slice_id"):
                    previous_path = record.get("previous_state_path")
                    self.state.require(isinstance(previous_path, str), "Slice gate repair predecessor is missing")
                    previous = self.access.guarded_load(previous_path, value)
                    self.state.require(previous.get("status") in {"implemented", "edited-unverified", "accepted"}
                                       and previous.get("slice_id") == record["slice_id"]
                                       and previous.get("author_agent_id") == record.get("agent_id"),
                                       "Slice gate repair differs from the reserved plan-gap author")
                    checkpoint = previous.get("integration_path")
                    if previous.get("status") == "accepted":
                        repo_events = self.access.history(Path(contract_path).parent / record["repo"], value)
                        gate = repo_events[-1][2].get("slice_gate_reservation", {}) if repo_events else {}
                        failure = self.access.guarded_load(gate.get("path"), value) if gate.get("path") else {}
                        checkpoint = failure.get("dependency_checkpoint", {}).get("path")
                else:
                    self.state.require(record.get("phase") == "review-fix" and record.get("action") == "integration-fix",
                                       "A slice plan-gap reserves this repository")
                self.state.require(record.get("slice_id") in gap_reserved["authorization"]["execution_order"]
                                   and isinstance(checkpoint, str), "A slice plan-gap reserves this repository")
                bound = self.access.guarded_load(checkpoint, value)
                self.state.require(bound.get("authorization_path") == gap_reserved["record"]["authorization_path"]
                                   and bound.get("authorization_sha256") == gap_reserved["record"]["authorization_sha256"],
                                   "Integration phase differs from the reserved plan-gap")
            if reserved:
                checkpoint = record.get("integration_checkpoint_path")
                if record.get("phase") == "review-fix" and record.get("action") == "review-fix" and record.get("slice_id"):
                    previous_path = record.get("previous_state_path")
                    self.state.require(isinstance(previous_path, str), "Slice repair predecessor is missing")
                    previous = self.access.guarded_load(previous_path, value)
                    self.state.require(previous.get("status") == "needs-fix" and previous.get("slice_id") == record["slice_id"]
                                       and previous.get("author_agent_id") == record.get("agent_id"),
                                       "Slice review repair differs from the reserved author")
                    checkpoint = previous.get("integration_path")
                else:
                    self.state.require(record.get("phase") == "review-fix" and record.get("action") == "integration-fix",
                                       "A slice repo repair reserves this repository")
                self.state.require(record.get("slice_id") in reserved["authorization"]["execution_order"]
                    and isinstance(checkpoint, str), "A slice repo repair reserves this repository")
                bound = self.access.guarded_load(checkpoint, value)
                self.state.require(bound.get("authorization_path") == reserved["record"]["authorization_path"]
                    and bound.get("authorization_sha256") == reserved["record"]["authorization_sha256"],
                    "Integration phase differs from the reserved repo repair")
            repo_events = self.access.history(Path(contract_path).parent / record["repo"])
            self.state.require(
                continuation
                or not self.access.pending_repo_recovery(contract_path, value, record["repo"], repo_events),
                "A pending repo partial repair reserves this repo",
            )
        elif (
            record["event"] == "phase-start"
            and record["phase"] in {"implement", "review-fix", "gate-fix"}
            and record.get("repo") is None
        ):
            self.state.require(
                not any(
                    self.access.pending_repo_recovery(
                        contract_path,
                        value,
                        candidate,
                        self.access.history(Path(contract_path).parent / candidate),
                    )
                    for candidate in value["repos"]
                ),
                "A pending repo partial repair reserves a repository",
            )
        if record["phase"] == "gate-fix" and slice_id is None and record["event"] == "phase-start":
            repo = record.get("repo")
            self.state.require(repo in value["repos"], "Gate-fix phase requires a repo")
            self.access.check_related_budgets(value, repo, contract_path)
            audited = self.access.validate_history(contract_path, repo)
            self.state.require(
                audited["gate_fix_budget"]["remaining_attempts"] > 0, "Gate-fix budget exhausted"
            )
        if repair and record["event"] == "phase-start":
            repo = record.get("repo")
            self.state.require(repo in value["repos"], "Repair phase requires a repo")
            events = self.access.history(Path(contract_path).parent / repo)
            self.state.require(events, "Repair phase requires lifecycle history")
            self.state.require(
                continuation or not self.access.pending_repo_recovery(contract_path, value, repo, events),
                "A pending repo partial repair reserves this repo",
            )
            previous_path, previous = events[-1][1:]
            action = record.get("action")
            self.state.require(
                action in ({"gate-fix"} if record["phase"] == "gate-fix" else {"review-fix", "plan-gap"}),
                "Repair phase action mismatch",
            )
            self.state.require(
                record.get("previous_state_path") == str(previous_path)
                and record.get("previous_state_sha256") == self.access.guarded_sha(previous_path, value),
                "Repair phase previous state mismatch",
            )
            self.state.require(
                self.access.timestamp(previous["at"])
                <= self.access.timestamp(record["at"])
                <= datetime.now(timezone.utc),
                "Repair phase start time is stale or future",
            )
            counter = "attempt" if action == "gate-fix" else "round"
            expected_counter = (
                previous.get("gate_fix_count", 0) + 1
                if action == "gate-fix"
                else previous.get("latest_review_round", 0)
            )
            self.state.require(record.get(counter) == expected_counter, "Repair phase counter mismatch")
            author = previous.get("current_author_agent_id") or previous.get("original_agent_id")
            if record.get("repair_recovery_path"):
                path = self.artifacts.run_local_evidence_path(
                    record["repair_recovery_path"],
                    Path(contract_path).parent,
                    value,
                    "Repo partial repair recovery",
                )
                declaration = self.access.guarded_load(path, value)
                if not continuation:
                    prepared = self.access.review_fix_next(
                        contract_path,
                        repo,
                        record.get("capsule_path"),
                        declaration.get("phase_id"),
                        identifier,
                    )
                    self.state.require(prepared.get("status") == "ready", str(prepared.get("blocker")))
                    self.state.require(
                        declaration == prepared.get("recovery"), "Repo partial recovery declaration mismatch"
                    )
                self.state.require(
                    action == "review-fix" and previous.get("status") == "blocked",
                    "Repo partial recovery requires blocked review-fix",
                )
                author = declaration["author_agent_id"]
            self.state.text(author, "current author")
            self.state.require(record.get("agent_id") == author, "Repair phase author mismatch")
            if value.get("author_rotation", "resume") == "capsule":
                capsule_path = self.artifacts.run_local_evidence_path(
                    record.get("capsule_path"), Path(contract_path).parent, value, "Repair capsule"
                )
                capsule = self.access.guarded_load(capsule_path, value)
                self.access.bound(value, repo, capsule)
                self.state.require(
                    capsule.get("written_by") == author
                    and capsule.get("source_fingerprint") == previous.get("source_fingerprint"),
                    "Repair phase capsule author/source mismatch",
                )
                capsule_manifest_path = self.artifacts.run_local_evidence_path(
                    capsule.get("manifest_path"), Path(contract_path).parent, value, "Repair capsule manifest"
                )
                capsule_manifest = self.state.checked_manifest(
                    capsule_manifest_path, loader=lambda path: self.access.guarded_load(path, value)
                )
                self.state.require(
                    capsule_manifest["fingerprint"] == previous.get("source_fingerprint"),
                    "Repair phase capsule manifest mismatch",
                )
        if record["event"] == "phase-end":
            start_path = directory / (record["phase_id"] + "-start.json")
            start = self.access.guarded_load(self.artifacts.absolute_file(start_path, value), value)
            self.state.require(
                all(
                    record.get(k) == start.get(k)
                    for k in ("run_id", "workflow", "repo", "phase", "session_id", "slice_id")
                ),
                "Phase end/start mismatch",
            )
            self.state.require(record.get("review_source_policy") == start.get("review_source_policy"),
                               "Review source policy differs from phase start")
            if repair:
                if start.get("repo_recovery_dependencies") is not None:
                    declaration = self.access.guarded_load(start["repair_recovery_path"], value)
                    self.state.require(
                        declaration.get("kind") == "ship-repo-partial-retry-continuation-v1",
                        "Unexpected recovery dependency observation",
                    )
                    record["repo_recovery_dependencies"] = self.access.repo_retry_dependency_snapshots(
                        contract_path,
                        value,
                        record["repo"],
                        declaration["finding_ids"],
                        require_current=False,
                    )
                self.state.require(
                    all(
                        record.get(k) == start.get(k)
                        for k in (
                            "action",
                            "previous_state_path",
                            "previous_state_sha256",
                            "round",
                            "attempt",
                            "capsule_path",
                        )
                    ),
                    "Repair phase end/start binding mismatch",
                )
                if record.get("status") == "passed":
                    self.state.text(record.get("agent_id"), "repair author")
                    if start.get("capsule_path"):
                        self.state.require(
                            record["agent_id"] != start.get("agent_id"), "Fresh repair must use a new author"
                        )
                    else:
                        self.state.require(
                            record["agent_id"] == start.get("agent_id"),
                            "Repair author changed without a capsule",
                        )
            self.state.require(
                self.access.timestamp(record["at"]) >= self.access.timestamp(start["at"]),
                "Negative phase duration",
            )
            self.state.require(
                record.get("status") in {"passed", "failed", "blocked", "interrupted"}, "Invalid phase status"
            )
            reason = record.get("end_reason")
            self.state.require(reason is None or reason in self.end_reasons, "Invalid phase end_reason")
            if value.get("telemetry_policy", {}).get("end_reason_required") and record["status"] != "passed":
                self.state.require(
                    reason is not None, "Non-passed phase needs end_reason (use unknown when not established)"
                )
            checkpoint = record.get("checkpoint_path")
            self.state.require(
                checkpoint is None or (isinstance(checkpoint, str) and Path(checkpoint).is_absolute()),
                "checkpoint_path must be absolute",
            )
            if (record["phase"] == "implement"
                    and ((record.get("slice_id") is None and value.get("telemetry_policy", {}).get("agent_implementation_required"))
                         or (record.get("slice_id") is not None and value.get("telemetry_policy", {}).get("agent_slice_implementation_required")))
                    and record.get("status") == "passed"):
                checkpoint_path = self.artifacts.run_local_evidence_path(
                    checkpoint, Path(contract_path).parent, value, "Implementation handoff checkpoint")
                record["checkpoint_sha256"] = self.access.guarded_sha(checkpoint_path, value)
            if checkpoint is not None and record["phase"] in {"review-fix", "gate-fix"}:
                checkpoint_path = self.artifacts.guarded_resolve(checkpoint, value)
                run_root = self.artifacts.guarded_resolve(Path(contract_path).parent, value)
                if checkpoint_path.is_relative_to(run_root) and self.access.guarded_exists(checkpoint, value):
                    record["checkpoint_sha256"] = self.access.guarded_sha(
                        self.artifacts.absolute_file(checkpoint, value), value
                    )
            if (
                checkpoint is not None
                and record["phase"] in {"checker", "requirement-check"}
                and value.get("_fix_amendments")
                and not recovery_evidence
            ):
                checkpoint_path = self.artifacts.run_local_evidence_path(
                    checkpoint, Path(contract_path).parent, value, "Checker result"
                )
                record["checkpoint_sha256"] = self.access.guarded_sha(checkpoint_path, value)
                self.state.require(
                    start.get("fix_amendment_sha256s")
                    == [item["sha256"] for item in value["_fix_amendments"]],
                    "Requirements changed during checker phase",
                )
            if record.get("agent_operation_path") is not None:
                self.bind_agent_operation(contract_path, value, record, start)
            record["start_sha256"] = self.access.guarded_sha(start_path, value)
        if (record.get("phase") == "implement" and record.get("slice_id") is not None
                and value.get("telemetry_policy", {}).get("agent_slice_implementation_required")):
            if record["event"] == "phase-start":
                path = Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py"
                spec = importlib.util.spec_from_file_location("ship_slice_author_phase_workflow", path)
                workflow = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(workflow)
                source_path = Path(__file__).with_name("slice_author_binding.py")
                source_spec = importlib.util.spec_from_file_location("ship_slice_author_phase_binding", source_path)
                binding = importlib.util.module_from_spec(source_spec)
                source_spec.loader.exec_module(binding)
                retry_path = Path(__file__).with_name("slice_author_retry.py")
                retry_spec = importlib.util.spec_from_file_location("ship_slice_author_phase_retry", retry_path)
                retry = importlib.util.module_from_spec(retry_spec)
                retry_spec.loader.exec_module(retry)
                ready = {"path": record.get("previous_state_path"), "sha256": record.get("previous_state_sha256")}
                schedule = value["slice_schedules"][record["repo"]]["sha256"]
                base = retry.base_identifier(value, record["repo"], record["slice_id"], ready, schedule, state=self.state)
                match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", record["phase_id"])
                allowed = ()
                if match:
                    _, prior, reference, _ = retry.validate_chain(contract_path, value, record["repo"], record["slice_id"],
                        base, int(match.group(1)), record["at"], workflow=workflow)
                    allowed = retry.allowed_paths(prior)
                    if prior.get("reconciliation") is not None:
                        current_value = workflow.contract(str(contract_path))
                        events = workflow.history(Path(contract_path).parent / record["repo"], current_value)
                        ref = prior["reconciliation"]["inventory"]["path"]
                        if events and events[0][2].get("slice_source_scope_path") == ref:
                            git_source = Path(__file__).with_name("git_slice_inventory.py")
                            git_spec = importlib.util.spec_from_file_location("ship_git_initial_retry_inventory", git_source)
                            git_inventory = importlib.util.module_from_spec(git_spec)
                            git_spec.loader.exec_module(git_inventory)
                            current = git_inventory.capture(current_value, record["repo"], workflow=workflow)
                        else:
                            current = workflow.capture_non_git_inventory(current_value, record["repo"])
                        self.state.match_source(current, prior["reconciliation"]["source"],
                                                workflow.repo_read_excludes(value, record["repo"]))
                    record["slice_author_retry"] = reference
                else:
                    self.state.require(not record["phase_id"].startswith(base + "-retry-"), "Invalid slice retry ID")
                observation = binding.observe(contract_path, value, record["repo"], record["slice_id"], workflow=workflow,
                                              allowed_touched=allowed)
                self.state.require(observation["ready_state"] == {"path": record.get("previous_state_path"),
                                   "sha256": record.get("previous_state_sha256")},
                                   "Slice author does not bind the ready repository")
                if match:
                    self.state.require(observation == prior["observation"], "Slice retry source changed after its decision")
                binding.verify_historical(contract_path, value, record["repo"], record["slice_id"],
                                          observation, record["at"], workflow=workflow, allowed_touched=allowed)
                record["slice_author_source"] = observation
                repo_events = workflow.history(Path(contract_path).parent / record["repo"], value)
                if repo_events and repo_events[0][2].get("git_slice_baselines_path") is not None:
                    source = Path(__file__).with_name("git_initial_slice_author.py")
                    spec = importlib.util.spec_from_file_location("ship_git_initial_author_phase", source)
                    git_author = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(git_author)
                    git_source = git_author.inventory.capture(value, record["repo"], workflow=workflow)
                    git_author.inventory.scope.match_scoped(git_source, observation["manifest"],
                        workflow.source_names(value, record["repo"]), workflow=workflow)
                    record["slice_author_git_source"] = git_author.observation(contract_path, value, record["repo"],
                        record["slice_id"], record["phase_id"], git_source, workflow=workflow)
            else:
                self.state.require(isinstance(start.get("slice_author_source"), dict),
                                   "Slice author start has no source observation")
                record["slice_author_source"] = start["slice_author_source"]
                if start.get("slice_author_git_source") is not None:
                    record["slice_author_git_source"] = start["slice_author_git_source"]
                if start.get("slice_author_retry") is not None:
                    record["slice_author_retry"] = start["slice_author_retry"]
        if (record.get("phase") == "review-fix" and record.get("slice_id") is not None
                and record.get("action") == "integration-fix"
                and value.get("telemetry_policy", {}).get("agent_slice_implementation_required")):
            path = Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py"
            spec = importlib.util.spec_from_file_location("ship_integration_phase_workflow", path)
            workflow = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(workflow)
            checkpoint_path = record.get("integration_checkpoint_path")
            checkpoint_record = workflow.guarded_load(checkpoint_path, value)
            authority = workflow.guarded_load(checkpoint_record["authorization_path"], value)
            plan_gap = authority.get("kind") == "autonomous-slice-plan-gap-v1"
            failed_check = authority.get("kind") == "autonomous-slice-failed-check-v2"
            source = Path(__file__).with_name("slice_plan_gap_phase.py" if plan_gap else
                                               "slice_failed_check_phase.py" if failed_check else "slice_repo_repair_phase.py")
            spec = importlib.util.spec_from_file_location("ship_integration_phase_binding", source)
            binding = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(binding)
            if record["event"] == "phase-start":
                integration_details = {}
                record["slice_integration_source"] = (binding.validate_start(contract_path, record, workflow=workflow)
                    if plan_gap or failed_check else binding.validate(contract_path, record, workflow=workflow, details=integration_details))
                repo_events = self.access.history(Path(contract_path).parent / record["repo"], value)
                if repo_events and repo_events[0][2].get("non_git_inventory_path") is not None:
                    self.state.require(value.get("telemetry_policy", {}).get("non_git_inventory_required") is True,
                                       "Unexpected integration inventory policy")
                    source = Path(__file__).with_name("slice_repo_scope_reconciliation.py")
                    spec = importlib.util.spec_from_file_location("ship_integration_inventory_binding", source)
                    inventory = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(inventory)
                    snapshot = workflow.capture_non_git_inventory(value, record["repo"])
                    inventory.match_expected(snapshot, integration_details.get("expected_states", {}),
                                             workflow.source_names(value, record["repo"]), workflow=workflow)
                    task_path = Path(contract_path).parent / "tasks" / (record["phase_id"] + ".json")
                    task = workflow.guarded_load(task_path, value)
                    registered = workflow.scope_input(task["touched"], value)
                    record["slice_integration_inventory"] = inventory.observation(
                        value, record["repo"], record["slice_id"], record["phase_id"],
                        workflow.guarded_sha(contract_path, value), record["integration_checkpoint_sha256"], snapshot,
                        workflow=workflow, registered=registered)
                elif repo_events and repo_events[0][2].get("slice_source_scope_path") is not None:
                    source = Path(__file__).with_name("git_slice_inventory.py")
                    spec = importlib.util.spec_from_file_location("ship_git_integration_inventory", source)
                    inventory = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(inventory)
                    initial = inventory.genesis(contract_path, value, record["repo"], workflow=workflow)
                    snapshot = inventory.capture(value, record["repo"], workflow=workflow)
                    inventory.scope.match_expected(snapshot, integration_details.get("expected_states", {}),
                                                   workflow.source_names(value, record["repo"]), workflow=workflow)
                    task_path = Path(contract_path).parent / "tasks" / (record["phase_id"] + ".json")
                    task = workflow.guarded_load(task_path, value)
                    registered = workflow.scope_input(task["touched"], value)
                    record["slice_git_integration_inventory"] = inventory.observation(
                        value, record["repo"], record["slice_id"], record["phase_id"],
                        workflow.guarded_sha(contract_path, value), record["integration_checkpoint_sha256"],
                        {"path": initial["path"], "sha256": initial["sha256"]}, snapshot, registered, workflow=workflow)
            else:
                self.state.require(all(record.get(key) == start.get(key) for key in (
                    "action", "previous_state_path", "previous_state_sha256", "round",
                    "integration_checkpoint_path", "integration_checkpoint_sha256")),
                    "Integration phase end differs from its start")
                observation = (binding.validate_end(contract_path, record, workflow=workflow) if plan_gap or failed_check else
                    binding.validate(contract_path, record, workflow=workflow, pending_edits=True,
                        allow_unknown_author=record.get("status") != "passed"))
                self.state.require(observation == start.get("slice_integration_source"),
                                   "Integration phase source binding changed")
                record["slice_integration_source"] = observation
                if plan_gap or failed_check:
                    task_path = Path(contract_path).parent / "tasks" / (record["phase_id"] + ".json")
                    journal_source = Path(__file__).with_name("slice_plan_gap_journal.py")
                    journal_spec = importlib.util.spec_from_file_location("ship_plan_gap_phase_journal", journal_source)
                    journal_binding = importlib.util.module_from_spec(journal_spec)
                    journal_spec.loader.exec_module(journal_binding)
                    journal_field = "slice_plan_gap_journal" if plan_gap else "slice_failed_check_journal"
                    inventory_field = "slice_plan_gap_end_inventory" if plan_gap else "slice_failed_check_end_inventory"
                    record[journal_field] = journal_binding.snapshot(contract_path, value, record["repo"],
                        record["slice_id"], record["phase_id"], task_path, workflow=workflow)
                    task = workflow.guarded_load(task_path, value)
                    registered = workflow.scope_input(task["touched"], value)
                    if start.get("slice_integration_inventory") is not None:
                        source = Path(__file__).with_name("slice_repo_scope_reconciliation.py")
                        module_spec = importlib.util.spec_from_file_location("ship_plan_gap_end_inventory", source)
                        module = importlib.util.module_from_spec(module_spec)
                        module_spec.loader.exec_module(module)
                        snapshot = workflow.capture_non_git_inventory(value, record["repo"])
                        observed = module.observation(value, record["repo"], record["slice_id"], record["phase_id"],
                            workflow.guarded_sha(contract_path, value), record["integration_checkpoint_sha256"], snapshot,
                            workflow=workflow, registered=registered)
                        record[inventory_field] = {"kind": "non-git", "observation": observed}
                    else:
                        self.state.require(start.get("slice_git_integration_inventory") is not None,
                                           "Slice plan-gap has no full source inventory")
                        source = Path(__file__).with_name("git_slice_inventory.py")
                        module_spec = importlib.util.spec_from_file_location("ship_plan_gap_end_git_inventory", source)
                        module = importlib.util.module_from_spec(module_spec)
                        module_spec.loader.exec_module(module)
                        initial = module.genesis(contract_path, value, record["repo"], workflow=workflow)
                        snapshot = module.capture(value, record["repo"], workflow=workflow)
                        observed = module.observation(value, record["repo"], record["slice_id"], record["phase_id"],
                            workflow.guarded_sha(contract_path, value), record["integration_checkpoint_sha256"],
                            {"path": initial["path"], "sha256": initial["sha256"]}, snapshot, registered, workflow=workflow)
                        record[inventory_field] = {"kind": "git", "observation": observed}
                if start.get("slice_integration_inventory") is not None:
                    record["slice_integration_inventory"] = start["slice_integration_inventory"]
                if start.get("slice_git_integration_inventory") is not None:
                    record["slice_git_integration_inventory"] = start["slice_git_integration_inventory"]
        if (record.get("phase") == "review-fix" and record.get("slice_id") is not None
                and record.get("action") != "integration-fix"
                and value.get("telemetry_policy", {}).get("agent_slice_implementation_required")):
            if record["event"] == "phase-start":
                path = Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py"
                spec = importlib.util.spec_from_file_location("ship_slice_repair_phase_workflow", path)
                workflow = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(workflow)
                source_path = Path(__file__).with_name("slice_author_binding.py")
                source_spec = importlib.util.spec_from_file_location("ship_slice_repair_phase_binding", source_path)
                binding = importlib.util.module_from_spec(source_spec)
                source_spec.loader.exec_module(binding)
                retry_path = Path(__file__).with_name("slice_repair_retry.py")
                retry_spec = importlib.util.spec_from_file_location("ship_slice_repair_phase_retry", retry_path)
                retry = importlib.util.module_from_spec(retry_spec)
                retry_spec.loader.exec_module(retry)
                previous = workflow.guarded_load(record.get("previous_state_path"), value)
                base = retry.base_identifier(record.get("previous_state_path"), value, workflow=workflow)
                match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", record["phase_id"])
                partial = None
                if match:
                    _, _, partial, recovery = retry.validate_chain(contract_path, value, record["repo"], record["slice_id"],
                        record["previous_state_path"], previous, int(match.group(1)), record["at"], workflow=workflow)
                    self.state.require(record.get("repair_recovery_path") == recovery,
                                       "Slice repair recovery does not match the previous attempt")
                else:
                    self.state.require(record.get("repair_recovery_path") is None,
                                       "Unexpected slice repair recovery")
                observation = binding.observe(contract_path, value, record["repo"], record["slice_id"],
                                              workflow=workflow, repair_state=record.get("previous_state_path"),
                                              partial_source=partial)
                self.state.require(observation["repair_state"]["sha256"] == record.get("previous_state_sha256"),
                                   "Slice repair does not bind the reviewed state")
                binding.verify_historical(contract_path, value, record["repo"], record["slice_id"], observation,
                                          record["at"], workflow=workflow, partial_source=partial)
                record["slice_repair_source"] = observation
            else:
                self.state.require(isinstance(start.get("slice_repair_source"), dict),
                                   "Slice repair start has no source observation")
                record["slice_repair_source"] = start["slice_repair_source"]
        if (record.get("phase") == "gate-fix" and record.get("slice_id") is not None
                and value.get("telemetry_policy", {}).get("agent_slice_implementation_required")):
            if record["event"] == "phase-start":
                path = Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py"
                spec = importlib.util.spec_from_file_location("ship_slice_gate_phase_workflow", path)
                workflow = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(workflow)
                source_path = Path(__file__).with_name("slice_author_binding.py")
                source_spec = importlib.util.spec_from_file_location("ship_slice_gate_phase_binding", source_path)
                binding = importlib.util.module_from_spec(source_spec)
                source_spec.loader.exec_module(binding)
                repo, slice_id = record["repo"], record["slice_id"]
                workflow.validate_history(str(contract_path), repo)
                repo_events = workflow.history(Path(contract_path).parent / repo, value)
                self.state.require(repo_events and str(repo_events[-1][1]) == record.get("gate_reservation_state_path")
                    and workflow.guarded_sha(repo_events[-1][1], value) == record.get("gate_reservation_state_sha256"),
                    "Slice gate repair does not bind the current reservation")
                reservation = repo_events[-1][2].get("slice_gate_reservation")
                self.state.require(isinstance(reservation, dict) and reservation.get("slice_id") == slice_id
                    and reservation.get("slice_state_path") == record.get("previous_state_path")
                    and reservation.get("slice_state_sha256") == record.get("previous_state_sha256")
                    and record.get("action") == "gate-fix",
                    "Slice gate repair reservation differs from its predecessor")
                base = "auto-slice-gate-fix-" + record["gate_reservation_state_sha256"]
                match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", record["phase_id"])
                self.state.require(record["phase_id"] == base or match is not None,
                                   "Slice gate repair phase differs from its reservation")
                previous = workflow.guarded_load(record["previous_state_path"], value)
                self.state.require(record.get("agent_id") == previous.get("author_agent_id")
                    and isinstance(record.get("agent_id"), str) and record["agent_id"],
                    "Slice gate repair must resume the original author")
                partial, recovery, allowed = None, None, ()
                if match:
                    retry_path = Path(__file__).with_name("slice_gate_retry.py")
                    retry_spec = importlib.util.spec_from_file_location("ship_slice_gate_phase_retry", retry_path)
                    retry = importlib.util.module_from_spec(retry_spec)
                    retry_spec.loader.exec_module(retry)
                    _, _, partial, recovery, allowed, _, report = retry.validate_chain(contract_path, value, repo, slice_id, record["previous_state_path"], previous,
                                         record["gate_reservation_state_path"], int(match.group(1)), record["at"], workflow=workflow)
                    if report is not None:
                        current = workflow.capture_non_git_inventory(workflow.contract(str(contract_path)), repo)
                        self.state.match_source(current, report["report"]["source"], workflow.repo_read_excludes(value, repo))
                self.state.require(record.get("repair_recovery_path") == recovery, "Slice gate repair recovery differs")
                observation = binding.observe(contract_path, value, repo, slice_id, workflow=workflow,
                    repair_state=record["previous_state_path"],
                    gate_failure={"path": reservation["path"], "sha256": reservation["sha256"]}, partial_source=partial,
                    allowed_touched=allowed)
                self.state.require(observation["ready_state"] == {"path": record["gate_reservation_state_path"],
                    "sha256": record["gate_reservation_state_sha256"]}, "Slice gate reservation changed")
                binding.verify_historical(contract_path, value, repo, slice_id, observation, record["at"],
                                          workflow=workflow, partial_source=partial, allowed_touched=allowed)
                record["slice_repair_source"] = observation
            else:
                self.state.require(isinstance(start.get("slice_repair_source"), dict)
                    and all(record.get(key) == start.get(key) for key in
                            ("action", "previous_state_path", "previous_state_sha256",
                             "gate_reservation_state_path", "gate_reservation_state_sha256")),
                    "Slice gate repair end differs from its start")
                self.state.require(record.get("agent_id") == start.get("agent_id")
                    or (record.get("status") != "passed" and record.get("agent_id") is None),
                    "Slice gate repair end author differs")
                record["slice_repair_source"] = start["slice_repair_source"]
        if record.get("review_source_policy") == "bound":
            self.bind_review_source(contract_path, value, record, start if record["event"] == "phase-end" else None)
        if record.get("phase") == "matrix-refresh" and record["event"] == "phase-end":
            self.state.require(start.get("fix_amendment_sha256s") == [item["sha256"] for item in value.get("_fix_amendments", [])],
                               "Requirements changed during matrix refresh")
        if (
            (record["phase"] in {"review-fix", "gate-fix"}
             or record["phase"] == "implement" and record["event"] == "phase-start" and slice_id is None)
            and record.get("repo") in value["repos"]
            and record.get("previous_state_path")
            and record.get("previous_state_sha256")
        ):
            previous_path = self.artifacts.run_local_evidence_path(
                record["previous_state_path"], Path(contract_path).parent, value, "Repair predecessor state"
            )
            self.state.require(
                self.access.guarded_sha(previous_path, value) == record["previous_state_sha256"],
                "Repair phase source capture predecessor mismatch",
            )
            previous = self.access.guarded_load(previous_path, value)
            self.access.bound(value, record["repo"], previous)
            self.state.require(
                previous.get("slice_id") == slice_id, "Repair phase source capture slice mismatch"
            )
            if record["phase"] == "implement":
                events = self.access.history(Path(contract_path).parent / record["repo"], value)
                self.state.require(events and events[-1][1] == previous_path and previous.get("status") == "ready",
                                   "Implementation phase requires the current ready state")
            scope = sorted(
                set(previous.get("scope", previous.get("touched", [])))
                | set(previous.get("source_scope", []))
            )
            if record.get("action") == "integration-fix" and record.get("slice_id") is not None:
                observation = (record.get("slice_integration_source") if record["event"] == "phase-start"
                               else start.get("slice_integration_source"))
                if isinstance(observation, dict) and isinstance(observation.get("start_manifest"), str):
                    source = self.access.manifest(value, record["repo"], observation["start_manifest"])
                    scope = sorted(set(scope) | set(source["files"]))
                if record.get("slice_integration_inventory") is not None or record.get("slice_git_integration_inventory") is not None:
                    task_path = Path(contract_path).parent / "tasks" / (record["phase_id"] + ".json")
                    task = self.access.guarded_load(task_path, value)
                    scope = sorted(set(scope) | set(self.access.scope_input(task["touched"], value)))
            elif record.get("slice_id") is not None and previous.get("integration_path"):
                source = self.access.event_manifest(value, record["repo"], previous)
                scope = sorted(set(scope) | set(source["files"]))
            retry_decision = None
            retry_binding = None
            if record["phase"] == "implement" and record["event"] == "phase-start":
                prefix = "auto-implement-" + record["previous_state_sha256"]
                matched = re.fullmatch(re.escape(prefix) + r"-retry-([1-9][0-9]*)", record["phase_id"])
                if matched:
                    attempt = int(matched.group(1))
                    self.state.require(attempt <= (value.get("autonomy", {}).get("technical_retries", 0)
                                                  + value.get("autonomy", {}).get("scope_reconciliation_retries", 0)
                                                  + value.get("autonomy", {}).get("recovery_retries", 0)),
                                       "Implementation retry budget exceeded")
                    technical_used = scope_used = 0
                    def load_retry_module(name):
                        source = Path(__file__).with_name(name + ".py")
                        spec = importlib.util.spec_from_file_location("ship_phase_retry_" + name, source)
                        module = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(module)
                        return module
                    separated = ("scope_reconciliation_retries" in value.get("autonomy", {})
                                 or attempt > value.get("autonomy", {}).get("technical_retries", 0))
                    policies = self.artifacts.read_policy(value)
                    def guarded_author_operation():
                        operation = load_retry_module("agent_operation")
                        def guard(contract, paths):
                            for path in (contract, *paths):
                                self.state.guard_excluded_paths(Path(path), policies, pinned=bool(policies))
                        operation.runtime_access = SimpleNamespace(guard=guard, state=self.state)
                        return operation
                    author_operation = guarded_author_operation() if separated else None
                    author_retry = load_retry_module("agent_implementation_retry") if separated else None
                    preintent = load_retry_module("author_preintent_retry")
                    facade = SimpleNamespace(guard_path=lambda path, _: self.state.guard_excluded_paths(
                        path, policies, pinned=bool(policies)), guarded_sha=self.access.guarded_sha, state=self.state)
                    for number in range(attempt):
                        if not separated:
                            continue
                        previous_id = prefix if number == 0 else prefix + "-retry-" + str(number)
                        marker, *_ = preintent.paths(contract_path, previous_id)
                        if self.access.guarded_exists(marker, value):
                            preintent.validate(contract_path, value, record["repo"], previous_id, previous_path,
                                               workflow=facade, journal=author_operation.operation_journal,
                                               agent=author_operation, live=False)
                            if technical_used < value.get("autonomy", {}).get("technical_retries", 0):
                                technical_used += 1
                            else:
                                recovery = load_retry_module("author_recovery_proof").successful(
                                    contract_path, value, record["repo"], record["previous_state_sha256"], previous_id,
                                    live=False, guard_path=self.artifacts.guard_path)
                                self.state.require(recovery is not None and self.access.timestamp(recovery["finished_at"])
                                                   <= self.access.timestamp(record["at"]),
                                                   "Implementation host recovery is missing or not yet complete")
                            continue
                        decision_file = Path(contract_path).parent / record["repo"] / "author" / previous_id / "retry-decision.json"
                        prior_decision = self.access.guarded_load(decision_file, value)
                        self.state.require(isinstance(prior_decision, dict) and isinstance(prior_decision.get("failure"), str),
                                           "Invalid implementation retry category")
                        if separated:
                            end_file = Path(contract_path).parent / "telemetry" / (previous_id + "-end.json")
                            prior_boundary = self.access.guarded_load(end_file, value)
                            observed = author_operation.inspect(Path(contract_path).parent / "operations", previous_id,
                                                                recorded_end=prior_boundary,
                                                                read_policy=lambda _: policies)
                            evidence = Path(contract_path).parent / record["repo"] / "author" / previous_id / "evidence"
                            actual_failure = author_retry.failure_for_decision(observed, evidence, prior_decision)
                            if (actual_failure is None and prior_boundary.get("status") == "blocked"
                                    and author_retry.completed_handoff(observed)
                                    and prior_decision.get("reconciliation") is not None):
                                actual_failure = "scope-reconciliation"
                            self.state.require(actual_failure == prior_decision["failure"],
                                               "Implementation retry category differs from observed author result")
                        if prior_decision["failure"] == "scope-reconciliation":
                            scope_used += 1
                        else:
                            technical_used += 1
                    self.state.require(technical_used <= value.get("autonomy", {}).get("technical_retries", 0)
                                       and scope_used <= value.get("autonomy", {}).get("scope_reconciliation_retries", 0),
                                       "Implementation retry category budget exceeded")
                    prior = prefix if attempt == 1 else prefix + "-retry-" + str(attempt - 1)
                    retry_path = Path(contract_path).parent / record["repo"] / "author" / prior / "retry-decision.json"
                    marker, *_ = preintent.paths(contract_path, prior)
                    retired = self.access.guarded_exists(marker, value)
                    if retired:
                        operation = author_operation or guarded_author_operation()
                        preintent.validate(contract_path, value, record["repo"], prior, previous_path,
                                           workflow=facade, journal=operation.operation_journal, agent=operation, live=False)
                        retry_path = marker
                    retry_decision = self.access.guarded_load(retry_path, value)
                    self.state.require(isinstance(retry_decision, dict) and retry_decision.get("schema_version") == 1
                        and retry_decision.get("phase_id") == prior and retry_decision.get("state_path") == str(previous_path)
                        and retry_decision.get("state_sha256") == record["previous_state_sha256"]
                        and isinstance(retry_decision.get("scope"), list)
                        and set(previous.get("scope", [])) <= set(retry_decision["scope"])
                        and isinstance(retry_decision.get("source_scope"), list)
                        and set(previous.get("source_scope", [])) <= set(retry_decision["source_scope"])
                        and isinstance(retry_decision.get("source"), dict), "Invalid implementation retry decision")
                    prior_end_path = Path(contract_path).parent / "telemetry" / (prior + "-end.json")
                    prior_task_path = Path(contract_path).parent / "tasks" / (prior + ".json")
                    retry_source = retry_decision["source"]
                    if retired:
                        self.state.require(retry_decision.get("failure") == "pre-intent"
                            and retry_decision.get("artifact_task_sha256") == self.access.guarded_sha(prior_task_path, value),
                            "Unstarted implementation retry differs from its task")
                    else:
                        prior_end = self.access.guarded_load(prior_end_path, value)
                        self.state.require(isinstance(prior_end, dict) and prior_end.get("phase_id") == prior
                        and prior_end.get("repo") == record["repo"] and prior_end.get("phase") == "implement"
                        and prior_end.get("event") == "phase-end" and prior_end.get("status") in {"blocked", "failed", "interrupted"}
                        and prior_end.get("previous_state_sha256") == record["previous_state_sha256"]
                        and retry_decision.get("phase_end_sha256") == self.access.guarded_sha(prior_end_path, value)
                        and retry_decision.get("task_sha256") == self.access.guarded_sha(prior_task_path, value),
                        "Implementation retry decision does not bind the previous attempt")
                    self.state.require(isinstance(retry_source.get("files"), dict)
                        and all(key in retry_source for key in ("repo_path", "head", "files"))
                        and retry_source.get("fingerprint") == self.state.digest(
                            {key: retry_source[key] for key in ("repo_path", "head", "files")}),
                        "Implementation retry decision does not bind the previous attempt")
                    scope = sorted(set(retry_decision["scope"]) | set(retry_decision["source_scope"]))
                    retry_binding = {"path": str(retry_path), "sha256": self.access.guarded_sha(retry_path, value)}
            coverage = None
            enumerated = None
            if slice_id is not None:
                declaration = value["slice_schedules"][record["repo"]]
                schedule, _ = self.access.checked_slice_schedule(value, record["repo"], declaration["path"])
                item = next(entry for entry in schedule["slices"] if entry["id"] == slice_id)
                coverage = item["write_scope"]
                if record["phase"] in {"review-fix", "gate-fix"}:
                    observation = record.get("slice_repair_source")
                    if isinstance(observation, dict) and isinstance(observation.get("manifest"), dict):
                        scope = sorted(set(scope) | set(observation["manifest"].get("files", {})))
                if not self.access.guarded_exists(Path(value["repo_paths"][record["repo"]]) / ".git", value):
                    enumerated = self.access.slice_capture_paths(value, record["repo"], coverage)
                    scope = sorted(set(scope) | set(enumerated))
                if record["event"] == "phase-end":
                    scope = sorted(
                        set(scope) | set(start.get("repair_source", {}).get("manifest", {}).get("files", {}))
                    )
            if (record["phase"] in {"review-fix", "gate-fix"} and record["event"] == "phase-end" and slice_id is None
                    and record["phase_id"].startswith(("auto-repair-", "auto-gate-repair-", "auto-plan-gap-"))):
                current_scope = self.artifacts.scope_input(previous["scope_path"], value)
                current_source_scope = self.artifacts.scope_input(previous["source_scope_path"], value)
                scope = sorted(set(scope) | set(current_scope) | set(current_source_scope))
            capture = self.state.capture(
                value["repo_paths"][record["repo"]],
                scope,
                previous.get("excludes", []),
                self.artifacts.repo_read_excludes(value, record["repo"]),
                policies=self.artifacts.read_policy(value),
            )
            if (record["phase"] in {"review-fix", "gate-fix"} and record["event"] == "phase-start" and slice_id is None
                    and record.get("action") in {"review-fix", "gate-fix", "plan-gap"}):
                kind = record["action"]
                prefix = {"review-fix": "auto-repair-", "gate-fix": "auto-gate-repair-",
                          "plan-gap": "auto-plan-gap-"}[kind] + record["previous_state_sha256"]
                matched = re.fullmatch(re.escape(prefix) + r"-retry-([1-9][0-9]*)", record["phase_id"])
                if matched:
                    attempt = int(matched.group(1))
                    self.state.require(attempt <= (value.get("autonomy") or {}).get("technical_retries", 0),
                                       "Review repair technical retry budget exceeded")
                    prior = prefix if attempt == 1 else prefix + "-retry-" + str(attempt - 1)
                    retry_path = Path(contract_path).parent / record["repo"] / "author" / prior / "retry-decision.json"
                    def load_retry_module(name):
                        spec = importlib.util.spec_from_file_location("ship_phase_retry_" + name, Path(__file__).with_name(name + ".py"))
                        module = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(module)
                        return module
                    operation = load_retry_module("agent_operation")
                    preintent = load_retry_module("repair_preintent_retry" if kind == "review-fix" else "gate_author_preintent")
                    marker, *_ = (preintent.paths(contract_path, record["repo"], prior) if kind == "review-fix"
                                  else preintent.paths(contract_path, record["repo"], prior, kind))
                    retired = self.access.guarded_exists(marker, value)
                    if retired:
                        policies = self.artifacts.read_policy(value)
                        facade = SimpleNamespace(guard_path=lambda path, _: self.state.guard_excluded_paths(
                            path, policies, pinned=bool(policies)), guarded_sha=self.access.guarded_sha, state=self.state)
                        args = (contract_path, value, record["repo"], prior, previous_path)
                        preintent.validate(*args, *(() if kind == "review-fix" else (kind,)),
                                           workflow=facade, journal=operation.operation_journal, agent=operation, live=False)
                        retry_path = marker
                    decision = self.access.guarded_load(retry_path, value)
                    if retired and kind != "review-fix":
                        decision = {**decision, "failure": "pre-intent",
                                    "scope": decision.get("scope", self.artifacts.scope_input(previous["scope_path"], value)),
                                    "source_scope": decision.get("source_scope", self.artifacts.scope_input(previous["source_scope_path"], value))}
                    end_path = Path(contract_path).parent / "telemetry" / (prior + "-end.json")
                    task_path = Path(contract_path).parent / "tasks" / (prior + ".json")
                    self.state.require(isinstance(decision, dict) and decision.get("schema_version") == 1
                        and decision.get("phase_id") == prior and decision.get("state_path") == str(previous_path)
                        and decision.get("state_sha256") == record["previous_state_sha256"]
                        and isinstance(decision.get("scope"), list)
                        and set(previous.get("scope", [])) <= set(decision["scope"])
                        and isinstance(decision.get("source_scope"), list)
                        and set(previous.get("source_scope", [])) <= set(decision["source_scope"])
                        and isinstance(decision.get("source"), dict), "Invalid review repair technical retry decision")
                    if retired:
                        self.state.require(decision.get("failure") == "pre-intent"
                            and decision.get("artifact_task_sha256") == self.access.guarded_sha(task_path, value),
                            "Unstarted repair retry differs from its task")
                    else:
                        prior_end = self.access.guarded_load(end_path, value)
                        self.state.require(isinstance(prior_end, dict) and prior_end.get("phase_id") == prior
                            and prior_end.get("phase") == record["phase"] and prior_end.get("action") == kind
                            and prior_end.get("repo") == record["repo"]
                            and prior_end.get("event") == "phase-end" and prior_end.get("status") in {"blocked", "failed", "interrupted"}
                            and prior_end.get("previous_state_sha256") == record["previous_state_sha256"]
                            and decision.get("phase_end_sha256") == self.access.guarded_sha(end_path, value)
                            and decision.get("task_sha256") == self.access.guarded_sha(task_path, value)
                            and decision.get("source") == prior_end.get("repair_source", {}).get("manifest"),
                            "Invalid review repair technical retry decision")
                        classifier = load_retry_module("agent_repair_retry")
                        seals = load_retry_module("agent_operation_evidence").sealed_paths(
                            contract_path, value, prior_end, state=self.state,
                            read_policy=self.artifacts.read_policy, require=self.state.require)
                        directory = Path(contract_path).parent / "operations"
                        actual = operation.inspect(directory, prior)
                        failure = classifier.observed_failure(actual, directory, prior, agent_operation=operation)
                        agent = actual.get("agent")
                        actual_id = agent.get("session_id") if isinstance(agent, dict) else actual.get("session_id")
                        predecessor = previous.get("current_author_agent_id") or previous.get("original_agent_id")
                        rotation = value.get("author_rotation", "resume") == "capsule"
                        self.state.require(bool(seals) and failure is not None and decision.get("failure") == failure
                            and isinstance(actual_id, str) and actual_id and actual_id == prior_end.get("agent_id")
                            and (actual_id != predecessor if rotation else actual_id == predecessor),
                            "Review repair retry does not bind an unsubmitted failure and its author")
                    self.state.require(self.artifacts.scope_input(previous["scope_path"], value) == decision["scope"]
                        and self.artifacts.scope_input(previous["source_scope_path"], value) == decision["source_scope"],
                        "Review repair scope changed after the retry decision")
                    if (decision["scope"] != previous.get("scope")
                            or decision["source_scope"] != previous.get("source_scope")):
                        policies = self.artifacts.read_policy(value)
                        scope_file = self.artifacts.guarded_resolve(Path(previous["scope_path"]).absolute(), value)
                        root = self.artifacts.guarded_resolve(Path(value["repo_paths"][record["repo"]]).absolute(), value)
                        baseline = self.artifacts.guarded_resolve(Path(previous["baseline_dir"]).absolute(), value)
                        touched = self.state.touched_scope.read(self.state, scope_file, record["repo"], root, baseline, policies)
                        self.state.require(touched is not None, "Expanded repair retry scope lacks first-touch evidence")
                        names = self.state.PathNames(root, self.artifacts.repo_read_excludes(value, record["repo"]))
                        confirmed = names.keys(touched["initial"] | touched["confirmed"])
                        observed = self.state.touched_scope.observations(self.state, touched, root, baseline, policies)
                        self.state.require(names.keys(decision["scope"]) == confirmed
                            and names.keys(observed) <= confirmed
                            and names.keys(decision["source_scope"]) - names.keys(previous.get("source_scope", []))
                                <= names.keys(decision["scope"]),
                            "Expanded repair retry scope has unconfirmed paths")
                    retry_scope = sorted(set(decision["scope"]) | set(decision["source_scope"]))
                    capture = self.state.capture(value["repo_paths"][record["repo"]], retry_scope,
                        previous.get("excludes", []), self.artifacts.repo_read_excludes(value, record["repo"]),
                        policies=self.artifacts.read_policy(value))
                    self.state.match_source(capture, decision["source"], self.artifacts.repo_read_excludes(value, record["repo"]))
                    retry_decision = decision
                    retry_binding = {"path": str(retry_path), "sha256": self.access.guarded_sha(retry_path, value)}
            if record["phase"] == "implement":
                expected = (retry_decision["source"] if retry_decision is not None else
                            self.access.event_manifest(value, record["repo"], previous))
                self.state.require(self.state.same_source(capture, expected,
                                                          self.artifacts.repo_read_excludes(value, record["repo"])),
                                   "Implementation source changed after retry decision" if retry_decision is not None
                                   else "Implementation source changed after preflight")
            if (record["event"] == "phase-start" and slice_id is None
                    and record.get("action") in {"gate-fix", "plan-gap"}):
                expected = (retry_decision["source"] if retry_decision is not None else
                            self.access.event_manifest(value, record["repo"], previous))
                self.state.match_source(capture, expected,
                                        self.artifacts.repo_read_excludes(value, record["repo"]))
            if record["event"] == "phase-start" and record.get("repair_recovery_path") and slice_id is None:
                self.state.require(
                    capture == self.access.event_manifest(value, record["repo"], previous),
                    "Retry source changed after recovery inspection",
                )
            if enumerated is not None:
                self.state.require(
                    self.access.slice_capture_paths(value, record["repo"], coverage) == enumerated,
                    "Slice source scope changed during capture; stabilize and retry",
                )
            record["repair_source"] = {
                "observed_at": datetime.now(timezone.utc).isoformat(),
                "contract_sha256": self.access.guarded_sha(contract_path, value),
                "manifest": capture,
            }
            if retry_binding is not None:
                key = "implementation_retry" if record["phase"] == "implement" else "review_repair_retry"
                record["repair_source"][key] = retry_binding
            if record.get("capsule_path"):
                capsule_path = self.artifacts.run_local_evidence_path(
                    record["capsule_path"], Path(contract_path).parent, value, "Repair capsule"
                )
                record["capsule_sha256"] = self.access.guarded_sha(capsule_path, value)
                capsule = self.access.guarded_load(capsule_path, value)
                capsule_manifest_path = self.artifacts.run_local_evidence_path(
                    capsule.get("manifest_path"), Path(contract_path).parent, value, "Repair capsule manifest"
                )
                record["capsule_manifest_sha256"] = self.access.guarded_sha(capsule_manifest_path, value)
            if coverage is not None:
                record["repair_source"]["scope_coverage"] = coverage
            if record["event"] == "phase-start":
                if record.get("repair_recovery_path"):
                    recovery_path = self.artifacts.run_local_evidence_path(
                        record["repair_recovery_path"],
                        Path(contract_path).parent,
                        value,
                        "Partial repair recovery",
                    )
                    record["repair_recovery_sha256"] = self.access.guarded_sha(recovery_path, value)
                prior = {}
                for name in self.access.guarded_names(directory, value):
                    if not name.endswith(("-start.json", "-end.json")):
                        continue
                    path = directory / name
                    boundary = self.access.guarded_load(path, value)
                    if (
                        boundary.get("phase") in {"review-fix", "gate-fix"}
                        and boundary.get("repo") == record["repo"]
                        and boundary.get("slice_id") == slice_id
                        and boundary.get("previous_state_path") == str(previous_path)
                        and boundary.get("previous_state_sha256") == record["previous_state_sha256"]
                    ):
                        prior[str(path)] = self.access.guarded_sha(path, value)
                record["prior_repair_boundaries"] = prior
        if (record.get("phase") == "implement" and record.get("slice_id") is None and record.get("repo") in value["repos"]):
            if record["event"] == "phase-start":
                events = self.access.history(Path(contract_path).parent / record["repo"], value)
                if events and events[0][2].get("git_worktree_inventory_path") is not None:
                    path = Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py"
                    spec = importlib.util.spec_from_file_location("ship_git_initial_author_phase_workflow", path)
                    workflow = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(workflow)
                    source = Path(__file__).with_name("git_initial_author.py")
                    spec = importlib.util.spec_from_file_location("ship_git_initial_author_phase", source)
                    git_author = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(git_author)
                    full = git_author.inventory.capture(value["repo_paths"][record["repo"]], Path(contract_path).parent,
                                                        value, record["repo"], workflow=workflow)
                    recorded = git_author.last_recorded_source(contract_path, value, record["repo"], workflow=workflow)
                    retry = record.get("repair_source", {}).get("implementation_retry")
                    if retry is not None:
                        decision = workflow.guarded_load(retry["path"], value)
                        expected = decision.get("git_source")
                        git_author.require_retry_boundary(expected, full, state=self.state,
                            read_excludes=workflow.repo_read_excludes(value, record["repo"]), require=self.state.require)
                    else:
                        self.state.require(not (set(recorded["unowned_paths"]) - set(recorded["protected_paths"])),
                                           "Git author predecessor contains unresolved visible work")
                        git_author.require_protected_drift(recorded["source"], full, recorded["protected_paths"],
                            record["repair_source"]["manifest"], state=self.state,
                            read_excludes=workflow.repo_read_excludes(value, record["repo"]), require=self.state.require)
                    git_author.inventory.require_scoped_projection(full, record["repair_source"]["manifest"],
                        state=self.state, read_excludes=workflow.repo_read_excludes(value, record["repo"]))
                    protection = None
                    if recorded["protected_paths"]:
                        protected = git_author.load("git_protected_baselines")
                        journal_spec = importlib.util.spec_from_file_location("ship_git_protected_phase_journal",
                            Path(__file__).with_name("operation_journal.py"))
                        journal = importlib.util.module_from_spec(journal_spec)
                        journal_spec.loader.exec_module(journal)
                        protection = protected.prepare_or_reuse(contract_path, value, record["repo"], record["phase_id"],
                            full, recorded["protected_paths"], workflow=workflow, journal=journal,
                            deadline=journal.autonomous_deadline(str(contract_path)))
                    record["author_git_source"] = git_author.observation(contract_path, value, record["repo"],
                        record["phase_id"], full, workflow=workflow, protected_paths=recorded["protected_paths"], protection=protection)
            elif start.get("author_git_source") is not None:
                record["author_git_source"] = start["author_git_source"]
        if (record.get("phase") in {"review-fix", "gate-fix"} and record.get("slice_id") is None
                and record.get("repo") in value["repos"]):
            events = self.access.history(Path(contract_path).parent / record["repo"], value)
            if events and events[0][2].get("git_worktree_inventory_path") is not None:
                path = Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py"
                spec = importlib.util.spec_from_file_location("ship_git_repair_phase_workflow", path)
                workflow = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(workflow)
                source = Path(__file__).with_name("git_initial_author.py")
                spec = importlib.util.spec_from_file_location("ship_git_repair_phase_author", source)
                git_author = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(git_author)
                if record["event"] == "phase-start":
                    self.state.require(str(events[-1][1]) == record.get("previous_state_path"),
                                       "Git repair predecessor changed")
                    recorded = git_author.last_recorded_source(contract_path, value, record["repo"], workflow=workflow)
                    full = git_author.inventory.capture(value["repo_paths"][record["repo"]], Path(contract_path).parent,
                                                        value, record["repo"], workflow=workflow)
                    reference = record.get("repair_source", {}).get("review_repair_retry")
                    decision = workflow.guarded_load(reference["path"], value) if reference else None
                    git_author.require_repair_predecessor(recorded, full, state=self.state,
                        read_excludes=workflow.repo_read_excludes(value, record["repo"]), require=self.state.require, decision=decision)
                    git_author.inventory.require_scoped_projection(full, record["repair_source"]["manifest"], state=self.state,
                        read_excludes=workflow.repo_read_excludes(value, record["repo"]))
                    protection = None
                    if recorded["protected_paths"]:
                        protected = git_author.load("git_protected_baselines")
                        journal_spec = importlib.util.spec_from_file_location("ship_git_repair_protected_journal",
                            Path(__file__).with_name("operation_journal.py"))
                        journal = importlib.util.module_from_spec(journal_spec)
                        journal_spec.loader.exec_module(journal)
                        protection = protected.prepare_or_reuse(contract_path, value, record["repo"], record["phase_id"],
                            full, recorded["protected_paths"], workflow=workflow, journal=journal,
                            deadline=journal.autonomous_deadline(str(contract_path)))
                    record["writer_git_source"] = git_author.observation(contract_path, value, record["repo"],
                        record["phase_id"], full, workflow=workflow, protected_paths=recorded["protected_paths"], protection=protection)
                elif start.get("writer_git_source") is not None:
                    record["writer_git_source"] = start["writer_git_source"]
                    full = git_author.inventory.capture(value["repo_paths"][record["repo"]], Path(contract_path).parent,
                                                        value, record["repo"], workflow=workflow)
                    record["writer_git_result"] = git_author.observation(contract_path, value, record["repo"],
                                                                          record["phase_id"], full, workflow=workflow)
        if (
            record["event"] == "phase-start"
            and (record["phase"] in {"checker", "requirement-check"} and value.get("_fix_amendments")
                 or record["phase"] == "checker" and value.get("workflow") == "fix"
                 and value.get("acceptance", {}).get("mode") == "scenario-probe"
                 and record.get("repo") in value["acceptance"]["scenario_probes"]
                 or record["phase"] == "matrix-refresh")
        ):
            repo = record.get("repo")
            self.state.require(repo in value["repos"], "Amended checker phase requires a repo")
            events = self.access.history(Path(contract_path).parent / repo, value)
            self.state.require(events, "Amended checker phase needs repository history")
            latest_path, latest = events[-1][1:]
            self.access.fresh(
                value,
                repo,
                latest["source_manifest"],
                sorted(set(latest["scope"]) | set(latest["source_scope"])),
                latest["excludes"],
            )
            record["fix_amendment_sha256s"] = [item["sha256"] for item in value.get("_fix_amendments", [])]
            record["fix_checker_state"] = {
                "path": str(latest_path),
                "sha256": self.access.guarded_sha(latest_path, value),
                "source_fingerprint": latest["source_fingerprint"],
            }
            evidence_paths = record.pop("checker_evidence_paths", [])
            self.state.require(
                isinstance(evidence_paths, list) and len(evidence_paths) == len(set(evidence_paths)),
                "Invalid checker evidence handoff",
            )
            record["fix_checker_evidence_hashes"] = self.access.seal_files(evidence_paths, value)
        record["schema_version"] = self.version
        if recovery_deadline is not None:
            self.state.require(datetime.now(timezone.utc) < recovery_deadline,
                               "Autonomous deadline expired before recovered review phase publication")
        def verify_before_link():
            if before_link is not None:
                before_link()
            if recovery_deadline is not None:
                self.state.require(datetime.now(timezone.utc) < recovery_deadline,
                                   "Autonomous deadline expired before recovered review phase publication")
            if publication_deadline is not None and datetime.now(timezone.utc) >= publication_deadline:
                raise TimeoutError("Phase publication deadline expired")

        if before_link is None and recovery_deadline is None and publication_deadline is None:
            self.state.write_once(output, record, pinned=True)
        else:
            self.state.write_once(output, record, pinned=True, before_link=verify_before_link)
        return record

    def bind_review_source(self, contract_path, value, record, start):
        """Capture the state-bound source at each boundary of a returned review."""
        repo = record.get("repo")
        self.state.require(repo in value["repos"], "Bound review requires a repository")
        root = Path(contract_path).parent
        directory = root / repo
        if record.get("slice_id") is not None:
            directory = directory / "slices" / record["slice_id"]
        events = self.access.history(directory, value)
        if start is not None and record.get("status") != "passed":
            previous_path = self.artifacts.run_local_evidence_path(
                start.get("previous_state_path"), root, value, "Review predecessor state")
            matches = [(path, event) for _, path, event in events
                       if self.artifacts.guarded_resolve(path, value) == self.artifacts.guarded_resolve(previous_path, value)]
            self.state.require(len(matches) == 1, "Review predecessor is missing from history")
            previous_path, previous = matches[0]
        else:
            self.state.require(bool(events), "Bound review requires a pre-review state")
            previous_path, previous = events[-1][1:]
        static_status = {"preflight": {"initialized"}, "pre-review": {"implemented", "edited-unverified"},
                         "gates": {"reviewed", "reviewed-with-findings"}}
        integration = None
        if record.get("phase") == "static-check" and record.get("integration_checkpoint_path") is not None:
            checkpoint_path = record["integration_checkpoint_path"]
            checkpoint_sha = record.get("integration_checkpoint_sha256")
            self.state.require(isinstance(checkpoint_path, str) and isinstance(checkpoint_sha, str),
                               "Static integration inspection needs a bound checkpoint")
            if start is None or record.get("status") == "passed":
                source = Path(__file__).with_name("autonomous_slice_checks.py")
                spec = importlib.util.spec_from_file_location("ship_static_checkpoint_checks", source)
                checks = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(checks)
                integration = checks.integration_checkpoint(Path(contract_path), value, repo, record["slice_id"],
                                                            checkpoint_path, checkpoint_sha)
            else:
                self.state.require(self.access.guarded_sha(checkpoint_path, value) == checkpoint_sha,
                                   "Static integration checkpoint changed")
                integration = self.access.guarded_load(checkpoint_path, value)
                self.state.require(isinstance(integration, dict), "Invalid static integration checkpoint")
            self.state.require(integration.get("mode") == "dependency-recheck"
                               and integration.get("previous_state_path") == str(previous_path)
                               and integration.get("previous_state_sha256") == self.access.guarded_sha(previous_path, value),
                               "Static integration checkpoint differs from the accepted slice")
        expected_status = ({"accepted"} if integration is not None else
                           static_status[record["action"]] if record.get("phase") == "static-check" else
                           {"gates-passed"} if record.get("phase") == "checker" else
                           {"implemented", "edited-unverified"} if record.get("phase") == "matrix-refresh" else
                           {"pre-review-passed"})
        self.state.require(previous.get("status") in expected_status,
                           "Bound read-only phase requires its current predecessor state")
        self.state.require(record.get("previous_state_path") == str(previous_path)
                           and record.get("previous_state_sha256") == self.access.guarded_sha(previous_path, value),
                           "Bound review state changed")
        reviewer_retry = re.fullmatch(re.escape("auto-review-" + record["previous_state_sha256"])
                                      + r"-retry-([1-9][0-9]*)", record["phase_id"])
        if (start is None and record.get("phase") == "review" and record.get("slice_id") is None
                and reviewer_retry and int(reviewer_retry.group(1)) > (value.get("autonomy") or {}).get("technical_retries", 0)):
            source = Path(__file__).with_name("reviewer_recovery_proof.py")
            self.artifacts.guard_path(source, value)
            spec = importlib.util.spec_from_file_location("ship_phase_reviewer_recovery", source)
            proof = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(proof)
            proof.require_chain(contract_path, value, repo, record["previous_state_sha256"], record["phase_id"], record["at"],
                                timestamp=self.access.timestamp, require=self.state.require, guard_path=self.artifacts.guard_path,
                                live=True)
        if start is not None:
            self.state.require(all(record.get(key) == start.get(key) for key in
                                   ("previous_state_path", "previous_state_sha256", "review_source_policy")),
                               "Bound review end differs from its start")
            if record.get("phase") == "static-check":
                self.state.require(record.get("action") == start.get("action"), "Static inspection stage changed")
                self.state.require(all(record.get(key) == start.get(key) for key in
                                       ("integration_checkpoint_path", "integration_checkpoint_sha256")),
                                   "Static inspection checkpoint changed")
        scope = sorted(set(previous.get("scope", previous.get("touched", [])))
                       | set(previous.get("source_scope", [])))
        if previous.get("integration_path") and record.get("slice_id") is not None:
            expected_source = self.access.event_manifest(value, repo, previous)
            scope = sorted(set(scope) | set(expected_source["files"]))
        if integration is not None:
            expected_source = self.access.manifest(value, repo, integration["start_manifest"])
            scope = sorted(expected_source["files"])
        capture = self.state.capture(value["repo_paths"][repo], scope, previous.get("excludes", []),
                                     self.artifacts.repo_read_excludes(value, repo),
                                     policies=self.artifacts.read_policy(value))
        if start is None or record.get("status") == "passed":
            expected = expected_source if integration is not None else self.access.event_manifest(value, repo, previous)
            self.state.match_source(expected, capture, self.artifacts.repo_read_excludes(value, repo))
        if start is not None and record.get("status") == "passed":
            observed = start.get("review_source")
            self.state.require(isinstance(observed, dict)
                               and observed.get("state_sha256") == record["previous_state_sha256"]
                               and observed.get("contract_sha256") == self.access.guarded_sha(contract_path, value)
                               and isinstance(observed.get("manifest"), dict),
                               "Bound review start observation is missing")
            self.state.match_source(observed["manifest"], capture, self.artifacts.repo_read_excludes(value, repo))
        record["review_source"] = {"observed_at": datetime.now(timezone.utc).isoformat(),
                                   "contract_sha256": self.access.guarded_sha(contract_path, value),
                                   "state_sha256": record["previous_state_sha256"], "manifest": capture}
        if (record.get("phase") == "checker" and value.get("telemetry_policy", {}).get("cross_repo_checker_binding_required")
                and (start is None or record.get("status") == "passed")):
            source = Path(__file__).with_name("cross_repo_observation.py")
            spec = importlib.util.spec_from_file_location("ship_cross_checker_observation", source)
            cross = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cross)
            if cross.required(value, repo):
                source = Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py"
                spec = importlib.util.spec_from_file_location("ship_cross_checker_workflow", source)
                cross_workflow = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(cross_workflow)
                observation = cross.observe(contract_path, value, repo, workflow=cross_workflow)
            else:
                observation = {"schema_version": 1, "owner": repo, "dependencies": []}
            if start is not None:
                self.state.require(observation == start.get("cross_repo_observation"),
                                   "Cross-repository checker source changed during assessment")
            record["cross_repo_observation"] = observation

    def bind_agent_operation(self, contract_path, value, record, start):
        """Seal the observed host result and its exact phase and task inputs."""
        identifier = record["phase_id"]
        root = Path(contract_path).parent
        directory = root / "operations"
        path = self.artifacts.run_local_evidence_path(record["agent_operation_path"], root, value,
                                                      "Agent operation task")
        self.state.require(self.artifacts.guarded_resolve(path, value)
                           == self.artifacts.guarded_resolve(directory / (identifier + "-task.json"), value),
                           "Agent operation task does not match the phase")
        spec = importlib.util.spec_from_file_location("ship_phase_agent_operation",
                                                       Path(__file__).with_name("agent_operation.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        task = module.load_task(directory, identifier, check_live_role=False)
        declaration_path = directory / (identifier + "-dispatch.json")
        module.runtime_access.guard(contract_path, [declaration_path])
        declaration, _ = module.operation_journal.read(declaration_path)
        module.validate_dispatch(task, declaration, start)
        observation = module.inspect(directory, identifier)
        self.state.require(observation.get("status") in {"result", "recovered-result", "incomplete-result", "process-failed", "invalid-result"},
                           "Agent operation has no completed observation")
        module.require_phase_status(observation, record["status"])
        agent = observation.get("agent")
        identity = agent.get("session_id") if agent else observation.get("session_id")
        self.state.require(record.get("agent_id") == identity, "Agent operation identity mismatch")
        paths = module.artifact_paths(directory, identifier, observation)
        for item in paths:
            self.artifacts.run_local_evidence_path(item, root, value, "Agent operation artifact")
        seals = self.access.seal_files(paths, value)
        self.state.require(module.inspect(directory, identifier) == observation,
                           "Agent operation changed during phase publication")
        record["agent_operation_artifact_hashes"] = seals
