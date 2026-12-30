"""Select the next supported step from durable lifecycle state.

This module is an internal scheduler, not yet a complete run supervisor. It
never treats an unsupported stage or a deadline as a successful run.
"""

from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import importlib.util
import os
from pathlib import Path


# The helper must be shared even when this file is loaded through multiple aliases.
# Key it by installation path so independently installed snapshots stay isolated.
import _imp
import sys

_loader_path = Path(__file__).resolve().with_name("module_loader.py")
_loader_key = "ship_module_loader:" + str(_loader_path)
_imp.acquire_lock()
try:
    _loader = sys.modules.get(_loader_key)
    if _loader is None:
        _loader_spec = importlib.util.spec_from_file_location(_loader_key, _loader_path)
        _loader = importlib.util.module_from_spec(_loader_spec)
        _loader_spec.loader.exec_module(_loader)
        sys.modules[_loader_key] = _loader
finally:
    _imp.release_lock()


def load(name):
    return _loader.load("ship_schedule_" + name, Path(__file__).with_name(name + ".py"))


review = load("autonomous_review")
gates = load("autonomous_gates")
implementation = load("autonomous_implementation")
repair = load("autonomous_repair")
gate_repair = load("autonomous_gate_repair")
assessment = load("autonomous_assessment")
setup = load("autonomous_setup")
archive_review = load("autonomous_archive_review")
archive_publication = load("autonomous_archive_publication")
workflow = review.workflow
journal = review.journal
runtime = review.phase.agent_operation.runtime_access
_slice_modules = None


def checks_started(contract, value, events, kind):
    """Rejoin an existing check worker before reconsidering its static inputs."""
    state_hash = workflow.guarded_sha(events[-1][1], value)
    task = contract.parent / "operations" / ("auto-" + kind + "-" + state_hash + "-gate-task.json")
    runtime.guard(contract, [task])
    return review.phase.artifact_exists(task)


def slice_components():
    """Load slice orchestration only for a contract that actually uses slices."""
    global _slice_modules
    if _slice_modules is None:
        _slice_modules = tuple(load(name) for name in (
            "autonomous_slice", "autonomous_slice_implementation", "autonomous_slice_checks",
            "autonomous_slice_review", "autonomous_slice_accept", "autonomous_slice_gate"))
    return _slice_modules


def require_review_policy(value):
    policy = value.get("telemetry_policy")
    if (not isinstance(policy, dict) or policy.get("repair_phase_required") is not True
            or policy.get("agent_review_required") is not True):
        raise ValueError("Autonomous scheduling requires repair telemetry and operation-bound independent review")


def binding(contract, value, now, *, inherited_policy=(), expected_contract_sha256=None):
    """Freeze run metadata and calculate the deadline without resetting on resume."""
    policy = value.get("autonomy")
    if not isinstance(policy, dict):
        raise ValueError("Autonomous scheduling requires the user's autonomy authorization")
    run = contract.parent / "run.json"
    control = contract.parent / "operations" / "scheduler-start.json"
    runtime.guard(contract, [run, control], inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    metadata, run_sha256 = journal.read(run)
    started = implementation.response.validate_run_metadata(metadata, value, require=workflow.require,
                                                             timestamp=workflow.timestamp)
    approved = workflow.timestamp(policy["approved_at"])
    if started > now or approved > now:
        raise ValueError("Scheduler run start or authorization is in the future")
    deadline = started + timedelta(seconds=policy["deadline_seconds"])
    if value.get("autonomy_deadline_at") is not None:
        deadline = min(deadline, workflow.timestamp(value["autonomy_deadline_at"]))
    record = {"schema_version": 1, "run_id": value["run_id"], "contract_path": str(contract),
              "contract_sha256": workflow.guarded_sha(contract, value), "run_sha256": run_sha256,
              "started_at": metadata["started_at"], "deadline_at": deadline.isoformat()}
    try:
        journal.publish(control, record, policy_contract=str(contract), inherited_policy=inherited_policy,
                        expected_contract_sha256=expected_contract_sha256)
    except FileExistsError:
        existing, _ = journal.read(control)
        if existing != record:
            raise ValueError("Scheduler binding differs from the original run metadata or contract")
    return deadline


def step(project_root, contract_path, host, executable, *, now=None, inherited_policy=(), expected_contract_sha256=None,
         attribution_dispatch=None, author_dispatch=None, reviewer_dispatch=None):
    """Reconcile one eligible repository step; callers control the outer loop."""
    policies = runtime.normalize_policy(inherited_policy)
    policies, expected_contract_sha256 = runtime.state.controller_binding.merge(
        contract_path, policies, expected_contract_sha256)
    if not policies and expected_contract_sha256 is None:
        path = Path(contract_path)
        if not path.is_absolute():
            raise ValueError("Scheduler needs absolute project and contract paths")
        with runtime.state.capture_open(path.resolve()) as handle:
            expected_contract_sha256 = hashlib.sha256(handle.read()).hexdigest()
        # Validate and select the protocol from the exact captured bytes before
        # following any contract-controlled paths or reading related artifacts.
        workflow.contract(str(contract_path), expected_sha256=expected_contract_sha256)
    if expected_contract_sha256 is None:
        guarded = runtime.state.guard_excluded_paths(Path(contract_path), policies, pinned=True)
        with runtime.state.capture_open(guarded) as handle:
            expected_contract_sha256 = hashlib.sha256(handle.read()).hexdigest()
    with runtime.state.controller_binding.scope(contract_path, policies, expected_contract_sha256):
        return _bound_step(project_root, contract_path, host, executable, now=now, inherited_policy=policies,
                           expected_contract_sha256=expected_contract_sha256,
                           **({"attribution_dispatch": attribution_dispatch} if attribution_dispatch is not None else {}),
                           **({"author_dispatch": author_dispatch} if author_dispatch is not None else {}),
                           **({"reviewer_dispatch": reviewer_dispatch} if reviewer_dispatch is not None else {}))


def _bound_step(project_root, contract_path, host, executable, *, now=None, inherited_policy=(),
                expected_contract_sha256=None, attribution_dispatch=None, author_dispatch=None, reviewer_dispatch=None):
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Scheduler needs absolute project and contract paths")
    if host not in {"codex", "claude"} or not isinstance(executable, str) or not Path(executable).is_absolute():
        raise ValueError("Scheduler requires an identified host and absolute executable")
    current_time = now if now is not None else datetime.now(timezone.utc)
    if not isinstance(current_time, datetime) or current_time.tzinfo is None:
        raise ValueError("Scheduler time requires a timezone")
    value = workflow.contract(str(contract), inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    if value.get("autonomy") is not None:
        require_review_policy(value)
    operations = contract.parent / "operations"
    runtime.guard(contract, [project, Path(executable), operations, operations / "scheduler.lock"],
                  inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    with workflow.state.open_directory(operations, create=True) as directory:
        fd = journal.descriptor_paths.open_shared_file("scheduler.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                       0o600, dir_fd=directory)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            deadline = binding(contract, value, current_time, inherited_policy=inherited_policy,
                               expected_contract_sha256=expected_contract_sha256)
            completion = contract.parent / "completion.json"
            runtime.guard(contract, [completion], inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
            if review.phase.artifact_exists(completion):
                return completion_step(project, contract, value, host, executable, inherited_policy=inherited_policy,
                                       expected_contract_sha256=expected_contract_sha256)
            if current_time >= deadline:
                return {"status": "blocked", "reason": "Autonomous deadline reached",
                        "deadline_at": deadline.isoformat()}
            scenario_before = (value.get("workflow") == "fix"
                               and value.get("acceptance", {}).get("mode") == "scenario-probe")
            if value.get("initialize_all_repos") or scenario_before:
                result = initialize_missing(project, contract, value, host, executable, deadline,
                                            inherited_policy=inherited_policy,
                                            expected_contract_sha256=expected_contract_sha256)
                if result is not None:
                    return result
            if scenario_before:
                result = load("autonomous_scenario_operation").advance_initial(project, contract, value, deadline)
                if result is not None:
                    return {**result, "deadline_at": deadline.isoformat()}
            return _step(project, contract, value, host, executable, deadline, inherited_policy=inherited_policy,
                         expected_contract_sha256=expected_contract_sha256,
                         **({"attribution_dispatch": attribution_dispatch} if attribution_dispatch is not None else {}),
                         **({"author_dispatch": author_dispatch} if author_dispatch is not None else {}),
                         **({"reviewer_dispatch": reviewer_dispatch} if reviewer_dispatch is not None else {}))
        finally:
            os.close(fd)


def initialize_missing(project, contract, value, host, executable, deadline, *, inherited_policy=(), expected_contract_sha256=None):
    """Capture every initial repository state before any implementation begins."""
    histories = {repo: workflow.history(contract.parent / repo, value) for repo in value["repos"]}
    missing = [repo for repo, events in histories.items() if not events]
    if not missing:
        return None
    if any(event[2].get("status") != "initialized" for events in histories.values() for event in events):
        return {"status": "blocked", "repo": missing[0],
                "reason": "Cannot initialize remaining repositories after lifecycle work started"}
    for repo, events in histories.items():
        if events:
            workflow.validate_history(str(contract), repo, inherited_policy=inherited_policy,
                                      expected_sha256=expected_contract_sha256)
    result = setup.advance(project, contract, missing[0], host, executable, inherited_policy=inherited_policy,
                           expected_contract_sha256=expected_contract_sha256)
    return {**result, "repo": missing[0], "deadline_at": deadline.isoformat()}


def supported_handoffs(value):
    """Select the source-bound handoff lifecycle; other coupling remains unsupported."""
    return workflow.repo_handoffs.supports_autonomous(value)


def attribute_sliced_failure(project, contract, value, repo, host, executable, kind, result, *, before_dispatch=None):
    """Independently identify scoped owners before any integrated-slice repair."""
    if (result.get("status") != "blocked" or result.get("phase_status") != "failed"
            or value.get("from_review") or not value.get("slice_schedules", {}).get(repo)
            or not value.get("telemetry_policy", {}).get("agent_slice_implementation_required")):
        return result
    if before_dispatch is not None and not isinstance(result.get("phase_id"), str):
        return {**result, "status": "uncertain", "reason": "Failed check identity requires reconciliation",
                "reconciliation_required": True, "next_action": "observe"}
    used, limit = result.get("technical_retries_used"), result.get("technical_retries_limit")
    if type(used) is int and type(limit) is int and 0 <= used <= limit:
        result = {**{key: item for key, item in result.items()
                     if key not in {"technical_retries_used", "technical_retries_limit"}},
                  "failed_check_budget": {"used": used, "limit": limit, "remaining": limit - used}}
    # The supervisor cannot yet safely reobserve attribution with exclusions.
    # Do not dispatch a new operation that it would immediately lose sight of.
    if workflow.read_policy(value):
        return {**{key: item for key, item in result.items() if key not in {"phase_id", "phase_status", "observation"}},
                "status": "uncertain", "stage": "slice-check-attribution", "failed_phase_id": result.get("phase_id"),
                "failed_phase_status": result["phase_status"],
                "reason": "Attribution with read exclusions requires reconciliation before dispatch or observation",
                "failed_check_observation": result.get("observation"),
                "observation": {"status": "unavailable", "possibly_live": True},
                "reconciliation_required": True, "next_action": "observe"}
    attribution = load("slice_failed_check_attribution")
    def mark_attribution(repo_id, check_kind, identifier, failed):
        before_dispatch(repo_id, check_kind, identifier, failed, result.get("observation"),
                        **({"failed_check_budget": result["failed_check_budget"]} if "failed_check_budget" in result else {}))
    observed = attribution.advance(project, contract, repo, host, executable, kind=kind,
                                   **({"before_dispatch": mark_attribution, "selected_failed_phase_id": result.get("phase_id")}
                                      if before_dispatch is not None else {}))
    result = {**{key: item for key, item in result.items() if key != "phase_status"},
              "failed_phase_status": result["phase_status"]}
    if "observation" in result:
        result = {**{key: item for key, item in result.items() if key != "observation"},
                  "failed_check_observation": result["observation"]}
    if observed.get("status") in {"running", "uncertain"} and "observation" not in observed:
        observed = {**observed, "observation": {"status": "unavailable", "possibly_live": True}}
    if observed.get("status") == "attributed":
        # Preserve the independently checked routing and original-author scopes
        # before attempting any budget reservation or writer dispatch.
        authorizer = load("slice_failed_check_authorization")
        try:
            authorized = authorizer.publish(
                project, contract, repo, observed["attribution_path"], observed["attribution_sha256"],
                attribution=attribution)
        except authorizer.PublicationUncertain as error:
            return {**result, "failed_phase_id": result.get("phase_id"), **observed, "status": "uncertain",
                    "reason": str(error), "authorization_path": error.path, "reconciliation_required": True,
                    "next_action": "inspect-evidence"}
        except (ValueError, KeyError, TimeoutError) as error:
            return {**result, "failed_phase_id": result.get("phase_id"), **observed, "status": "blocked",
                    "reason": "Failed-check authorization could not be verified: " + str(error)}
        try:
            reserved = load("slice_failed_check_reservation").reserve(
                project, contract, repo, observed["attribution_path"], observed["attribution_sha256"],
                attribution=attribution)
        except RuntimeError as error:
            return {**result, "failed_phase_id": result.get("phase_id"), **observed, "status": "uncertain",
                    "authorization_path": authorized["path"], "authorization_sha256": authorized["sha256"],
                    "reason": str(error), "reconciliation_required": True, "next_action": "inspect-evidence"}
        except (ValueError, KeyError, TimeoutError) as error:
            return {**result, "failed_phase_id": result.get("phase_id"), **observed, "status": "blocked",
                    "authorization_path": authorized["path"], "authorization_sha256": authorized["sha256"],
                    "reason": "Failed-check repair could not be reserved: " + str(error)}
        observed = {**observed, **reserved, "status": "recorded", "reservation_path": reserved["state_path"],
                    "authorization_path": authorized["path"], "authorization_sha256": authorized["sha256"]}
    return {**result, "failed_phase_id": result.get("phase_id"), **observed}


def _step(project, contract, value, host, executable, deadline, *, inherited_policy=(), expected_contract_sha256=None,
          attribution_dispatch=None, author_dispatch=None, reviewer_dispatch=None):
    def before_attribution(repo, kind, identifier, failed, failed_observation, *, failed_check_budget=None):
        attribution_dispatch(repo, kind, identifier, failed, deadline.isoformat(), failed_observation,
                             **({"failed_check_budget": failed_check_budget} if failed_check_budget is not None else {}))
    attribution_hook = {"before_dispatch": before_attribution} if attribution_dispatch is not None else {}
    for index, repo in enumerate(value["repos"]):
        policies, _ = workflow.helper_contract_binding(str(contract), (*workflow.read_policy(value), *inherited_policy),
                                                        expected_contract_sha256)
        if policies and repo in value.get("slice_schedules", {}):
            protected = workflow.with_read_policy(value, policies)
            try:
                protected_events = workflow.history(contract.parent / repo, protected)
            except (ValueError, OSError, KeyError, TypeError):
                # Preserve the digest's normal structured history error.
                protected_events = []
            reference = next((row[2].get("slice_failed_check_reservation") for row in reversed(protected_events)
                              if row[2].get("slice_failed_check_reservation") is not None), None)
            if (isinstance(reference, dict) and protected_events
                    and protected_events[-1][2].get("status") not in workflow.TERMINAL):
                return {"status": "blocked", "repo": repo, "stage": "slice-check-repair",
                        "reason": "Failed-check reservation history cannot be audited under read exclusions",
                        "diagnostic": {"history_audit": "unavailable"},
                        "authorization_path": reference.get("path"), "next_action": "inspect-evidence",
                        "deadline_at": deadline.isoformat()}
        summary = workflow.digest(str(contract), repo, inherited_policy=inherited_policy,
                                  expected_sha256=expected_contract_sha256)
        stale_assessment = (summary.get("status") == "failed" and value.get("workflow") == "fix"
                            and bool(value.get("_fix_amendments")) and summary.get("current_status") == "verified"
                            and summary.get("errors") == {"evidence": "Checker assessment is not current"})
        if summary["status"] != "ok" and not stale_assessment:
            return {"status": "blocked", "repo": repo, "reason": "Lifecycle digest failed", "digest": summary}
        events = workflow.history(contract.parent / repo, value)
        if events:
            workflow.validate_history(str(contract), repo, inherited_policy=inherited_policy,
                                      expected_sha256=expected_contract_sha256)
            latest = events[-1][2]
            reference = next((row[2].get("slice_failed_check_reservation") for row in reversed(events)
                              if row[2].get("slice_failed_check_reservation") is not None), None)
            if isinstance(reference, dict) and latest.get("status") not in workflow.TERMINAL:
                try:
                    pending = workflow.pending_slice_failed_check(str(contract), repo)
                except ValueError as error:
                    if str(error) != "Failed-check reservation with read exclusions requires reconciliation":
                        raise
                    return {"status": "blocked", "repo": repo, "stage": "slice-check-repair", "reason": str(error),
                            "authorization_path": reference.get("path"), "next_action": "inspect-evidence",
                            "deadline_at": deadline.isoformat()}
                if pending is not None:
                    result = load("autonomous_slice_failed_check").advance(project, contract, repo, host, executable,
                                                                            verify_models=True)
                    return {"repo": repo, "stage": "slice-check-repair", **result,
                            "reservation_path": pending["path"], "authorization_path": reference["path"],
                            "deadline_at": deadline.isoformat()}
        current = summary.get("current_status")
        if current == "verified":
            latest = events[-1][2]
            scope = sorted(set(latest.get("scope", [])) | set(latest.get("source_scope", [])))
            workflow.fresh(value, repo, latest["source_manifest"], scope, latest.get("excludes", []))
            workflow.fresh_non_git_inventory(value, repo, latest,
                allow_pending_archive=value.get("workflow") == "ship" and review.phase.artifact_exists(contract.parent / "completion.json"))
            if value.get("workflow") == "fix" and value.get("_fix_amendments"):
                gap = workflow.amendment_recheck_gap(str(contract), value, repo, latest, events)
                if gap["criterion_ids"]:
                    state_path = events[-1][1]
                    key = workflow.state.digest({"state_sha256": workflow.guarded_sha(state_path, value),
                                                 "amendment_sha256s": gap["amendment_sha256s"]})
                    request_path = contract.parent / repo / "amendment-recheck" / (key + ".json")
                    runtime.guard(contract, [request_path], inherited_policy=inherited_policy,
                                  expected_sha256=expected_contract_sha256)
                    with workflow.state.open_directory(request_path.parent, create=True):
                        pass
                    implementation.publish_once(contract, request_path, {"status": "edited-unverified",
                        "action": "amendment-recheck", "source_manifest": latest["source_manifest"]})
                    output = contract.parent / repo / ("state-" + str(len(events) + 1) + ".json")
                    review.helper(project, "transition", "--contract", contract, "--repo", repo,
                                  "--file", request_path, "--out", output)
                    return {"status": "edited-unverified", "repo": repo, "state_path": str(output),
                            "criterion_ids": gap["criterion_ids"], "deadline_at": deadline.isoformat()}
            if stale_assessment:
                return {"status": "blocked", "repo": repo, "reason": "Lifecycle digest failed", "digest": summary}
            continue
        if index and not value.get("independent_repos"):
            if supported_handoffs(value):
                workflow.repo_handoffs.observe_producers(value, repo, workflow=workflow)
                if current == "ready":
                    state_path, previous = events[-1][1:]
                    capture = contract.parent / repo / "handoffs" / (workflow.guarded_sha(state_path, value) + ".json")
                    runtime.guard(contract, [capture], inherited_policy=inherited_policy,
                                  expected_sha256=expected_contract_sha256)
                    if not review.phase.artifact_exists(capture):
                        workflow.repo_handoffs.capture(value, repo, state_path, previous, workflow=workflow,
                                                       journal=journal, deadline=deadline.isoformat())
                    else:
                        workflow.repo_handoffs.validate_capture(value, repo, state_path, previous, workflow=workflow,
                                                                journal=journal, current=True)
                elif current not in {"uninitialized", "initialized"}:
                    workflow.repo_handoffs.repair_reference(value, repo, workflow=workflow, journal=journal)
            else:
                return {"status": "blocked", "repo": repo, "stage": current,
                        "reason": "Cross-repository build and sync scheduling is not implemented"}
        if current == "uninitialized":
            result = setup.advance(project, contract, repo, host, executable, inherited_policy=inherited_policy,
                                   expected_contract_sha256=expected_contract_sha256)
        elif current == "initialized":
            if ((any(item.get("kind") == "static" for item in value["preflight_checks"][repo])
                 or any(item.get("repo") == repo and item.get("kind") == "static"
                        and workflow.contract_rules.is_autonomous_prerequisite(item)
                        for item in value.get("prerequisites", [])))
                    and not checks_started(contract, value, events, "preflight")):
                static = load("autonomous_static_checks").advance(project, contract, repo, host, executable,
                                                                   stage="preflight", verify_models=True)
                if static.get("status") != "observed":
                    return {**static, "repo": repo, "stage": "static-preflight", "deadline_at": deadline.isoformat()}
            result = gates.advance(project, contract, repo, kind="preflight")
        elif current == "ready" and not value.get("from_review") and value.get("slice_schedules", {}).get(repo):
            slice_selection, slice_implementation, slice_checks, slice_review, slice_accept, slice_gate = slice_components()
            selected = slice_selection.next_action(contract, value, repo, workflow=workflow)
            if selected["status"] == "blocked":
                result = selected
            elif selected["action"] == "implement" and value.get("telemetry_policy", {}).get("agent_slice_implementation_required"):
                result = slice_implementation.advance(project, contract, repo, selected["slice_id"], host, executable,
                                                      verify_models=True)
            elif selected["action"] == "pre-review":
                slice_id = selected["slice_id"]
                slice_events = workflow.history(contract.parent / repo / "slices" / slice_id, value)
                if (slice_events and any(item.get("kind") == "static" for item in value["pre_review_checks"][repo])
                        and not checks_started(contract, value, slice_events, "slice-pre-review")):
                    static = load("autonomous_static_checks").advance(project, contract, repo, host, executable,
                        stage="pre-review", slice_id=slice_id, verify_models=True)
                    if static.get("status") != "observed":
                        return {**static, "repo": repo, "slice_id": slice_id, "stage": "slice-static-pre-review",
                                "deadline_at": deadline.isoformat()}
                ref = events[-1][2].get("slice_gate_reservation") if events else None
                reserved = (slice_events and isinstance(ref, dict) and ref.get("slice_id") == slice_id
                            and ref.get("slice_state_path") == str(slice_events[-1][1])
                            and ref.get("slice_state_sha256") == workflow.guarded_sha(slice_events[-1][1], value))
                if reserved and value.get("telemetry_policy", {}).get("agent_slice_implementation_required"):
                    result = load("autonomous_slice_gate_repair").advance(project, contract, repo, slice_id, host,
                                                                         executable, verify_models=True)
                else:
                    result = slice_checks.advance(project, contract, repo, slice_id)
                    if (result.get("status") == "blocked" and result.get("repairable_failures")
                            and value.get("telemetry_policy", {}).get("agent_slice_implementation_required")):
                        result = load("autonomous_slice_gate_repair").advance(project, contract, repo, slice_id, host,
                                                                             executable, verify_models=True)
            elif selected["action"] == "review":
                result = slice_review.advance(project, contract, repo, selected["slice_id"], host, executable,
                                              verify_models=True)
            elif selected["action"] == "review-fix" and value.get("telemetry_policy", {}).get("agent_slice_implementation_required"):
                result = load("autonomous_slice_repair").advance(project, contract, repo, selected["slice_id"], host,
                                                                executable, verify_models=True)
            elif selected["action"] == "accept":
                result = slice_accept.advance(project, contract, repo, selected["slice_id"])
            elif selected["action"] == "slice-gate":
                if value.get("telemetry_policy", {}).get("agent_slice_implementation_required"):
                    result = load("autonomous_slice_integration").advance(project, contract, repo)
                else:
                    gate = slice_gate.advance(project, contract, repo)
                    result = {"status": "blocked", "stage": "slice-integration",
                              "gate_path": gate["gate_path"],
                              "reason": "Autonomous integration requires operation-bound slice authors"}
            else:
                result = {"status": "blocked", "stage": "slice-" + selected["action"],
                          "slice_id": selected["slice_id"], "reason": "Autonomous handling for this slice stage is not implemented"}
            if selected.get("slice_id") is not None:
                result = {**result, "slice_id": selected["slice_id"]}
            if selected.get("action"):
                result = {"stage": "slice-" + selected["action"], **result}
        elif current == "ready" and not value.get("from_review") and not value.get("slice_schedules", {}).get(repo):
            if not value.get("telemetry_policy", {}).get("agent_implementation_required"):
                return {"status": "blocked", "repo": repo, "stage": current,
                        "reason": "Autonomous author requires operation-bound implementation policy"}
            options = ({"before_dispatch": lambda identifier: author_dispatch(repo, identifier, deadline.isoformat()),
                        "enforce_deadline": True}
                       if author_dispatch is not None else {})
            result = implementation.advance(project, contract, repo, host, executable, **options)
        elif current in {"implemented", "edited-unverified"}:
            if (any(item.get("kind") == "static" for item in value["pre_review_checks"][repo])
                    and not checks_started(contract, value, events, "pre-review")):
                static = load("autonomous_static_checks").advance(project, contract, repo, host, executable,
                                                                   stage="pre-review", verify_models=True)
                if static.get("status") != "observed":
                    return {**static, "repo": repo, "stage": "static-pre-review", "deadline_at": deadline.isoformat()}
            matrix_refresh = None
            if value.get("workflow") == "fix" and value.get("_fix_amendments"):
                refreshed = load("autonomous_matrix_refresh").advance(project, contract, repo, host, executable)
                if refreshed.get("status") != "ready":
                    return {**refreshed, "repo": repo, "deadline_at": deadline.isoformat()}
                if refreshed.get("phase_id") is not None:
                    matrix_refresh = refreshed
            if (value.get("telemetry_policy", {}).get("agent_gate_repair_required") and not value.get("from_review")
                    and not value.get("slice_schedules", {}).get(repo)):
                result = (gate_repair.advance(project, contract, repo, host, executable, matrix_refresh=matrix_refresh)
                          if matrix_refresh else gate_repair.advance(project, contract, repo, host, executable))
            else:
                result = (gates.advance(project, contract, repo, kind="pre-review", matrix_refresh=matrix_refresh)
                          if matrix_refresh else gates.advance(project, contract, repo, kind="pre-review"))
                result = attribute_sliced_failure(project, contract, value, repo, host, executable, "pre-review", result,
                                                  **attribution_hook)
        elif current == "pre-review-passed":
            options = ({"before_dispatch": lambda identifier: reviewer_dispatch(repo, identifier, deadline.isoformat()),
                        "enforce_deadline": True}
                       if reviewer_dispatch is not None else {})
            result = review.advance(project, contract, repo, host, executable, verify_models=True, **options)
        elif current == "needs-fix" and not value.get("from_review") and value.get("slice_schedules", {}).get(repo):
            if not value.get("telemetry_policy", {}).get("agent_slice_implementation_required"):
                return {"status": "blocked", "repo": repo, "stage": current,
                        "reason": "Autonomous slice recovery requires operation-bound authors"}
            result = load("autonomous_slice_repo_repair").advance(project, contract, repo, host, executable,
                                                                  verify_models=True)
        elif current == "needs-fix" and not value.get("from_review") and not value.get("slice_schedules", {}).get(repo):
            if not value.get("telemetry_policy", {}).get("agent_repair_required"):
                return {"status": "blocked", "repo": repo, "stage": current,
                        "reason": "Autonomous repair requires operation-bound repair policy"}
            result = repair.advance(project, contract, repo, host, executable)
        elif current in {"reviewed", "reviewed-with-findings"}:
            if (any(item.get("kind") == "static" for item in value["required_gates"][repo])
                    and not checks_started(contract, value, events, "gates")):
                static = load("autonomous_static_checks").advance(project, contract, repo, host, executable,
                                                                   stage="gates", verify_models=True)
                if static.get("status") != "observed":
                    return {**static, "repo": repo, "stage": "static-gates", "deadline_at": deadline.isoformat()}
            if (value.get("telemetry_policy", {}).get("agent_gate_repair_required") and not value.get("from_review")
                    and not value.get("slice_schedules", {}).get(repo)):
                result = gate_repair.advance(project, contract, repo, host, executable)
            else:
                result = gates.advance(project, contract, repo)
                result = attribute_sliced_failure(project, contract, value, repo, host, executable, "gates", result,
                                                  **attribution_hook)
        elif current == "gates-passed" and value.get("telemetry_policy", {}).get("agent_checker_required"):
            if (value.get("workflow") == "fix" and value.get("acceptance", {}).get("mode") == "scenario-probe"
                    and repo in value["acceptance"]["scenario_probes"]):
                outcome = load("autonomous_scenario_operation").advance_final(project, contract, value, repo, deadline)
                if outcome is not None:
                    return {**outcome, "repo": repo, "deadline_at": deadline.isoformat()}
            if (value.get("telemetry_policy", {}).get("agent_plan_gap_required") and not value.get("from_review")
                    and value.get("slice_schedules", {}).get(repo)):
                result = load("autonomous_slice_plan_gap").advance(project, contract, repo, host, executable)
            elif (value.get("telemetry_policy", {}).get("agent_plan_gap_required") and not value.get("from_review")
                    and not value.get("slice_schedules", {}).get(repo)):
                result = gate_repair.advance(project, contract, repo, host, executable, kind="plan-gap")
            else:
                result = assessment.advance(project, contract, repo, host, executable)
        else:
            return {"status": "blocked", "repo": repo, "stage": current,
                    "reason": "Autonomous handling for this lifecycle stage is not implemented"}
        stages = {"uninitialized": "setup", "initialized": "preflight", "ready": "implementation",
                  "implemented": "pre-review", "edited-unverified": "pre-review",
                  "pre-review-passed": "review", "needs-fix": "review-fix",
                  "reviewed": "gates", "reviewed-with-findings": "gates", "gates-passed": "assessment"}
        policy = value.get("autonomy", {})
        for name in ("technical_retries", "scope_reconciliation_retries", "preflight_recovery_retries"):
            if name + "_used" in result and name + "_limit" not in result and name in policy:
                result[name + "_limit"] = policy[name]
        return {"stage": stages.get(current, current), "lifecycle_status": current, **result,
                "repo": repo, "deadline_at": deadline.isoformat()}
    completion = contract.parent / "completion.json"
    runtime.guard(contract, [completion], inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    review.helper(project, "complete", "--contract", contract, "--out", completion)
    return completion_step(project, contract, value, host, executable, inherited_policy=inherited_policy,
                           expected_contract_sha256=expected_contract_sha256)


def completion_step(project, contract, value, host, executable, *, inherited_policy=(), expected_contract_sha256=None):
    verify_completion = completion_status
    if inherited_policy or expected_contract_sha256 is not None:
        def verify_completion(target, selected):
            authenticated = workflow.contract(str(target), inherited_policy=inherited_policy,
                                              expected_sha256=expected_contract_sha256)
            return completion_status(target, authenticated, inherited_policy=inherited_policy,
                                     expected_contract_sha256=expected_contract_sha256)
    result = verify_completion(contract, value)
    active = contract.parent / "archive/active-transaction.json"
    runtime.guard(contract, [active], inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    if result.get("status") != "completed" and review.phase.artifact_exists(active):
        return archive_publication.advance(project, contract, value, verify_completion=verify_completion,
                                           inherited_policy=inherited_policy, expected_contract_sha256=expected_contract_sha256)
    if result.get("status") == "blocked" and result.get("stage") == "archive":
        reviewed = archive_review.advance(project, contract, host, executable, verify_completion=verify_completion,
                                          inherited_policy=inherited_policy, expected_contract_sha256=expected_contract_sha256)
        if (reviewed.get("status") == "blocked" and reviewed.get("stage") == "archive"
                and reviewed.get("selection_path") and not reviewed.get("unresolved_indexes")):
            return archive_publication.advance(project, contract, value, verify_completion=verify_completion,
                inherited_policy=inherited_policy, expected_contract_sha256=expected_contract_sha256,
                preparation_path=reviewed["preparation_path"], inventory_path=reviewed["indexes_path"],
                selection_path=reviewed["selection_path"])
        return reviewed
    return result


def completion_status(contract, value, *, inherited_policy=(), expected_contract_sha256=None):
    """Reconcile a published certificate with current source and sealed history."""
    path = contract.parent / "completion.json"
    runtime.guard(contract, [path], inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    certificate = workflow.guarded_load(path, value)
    if (not isinstance(certificate, dict) or certificate.get("schema_version") != 2
            or certificate.get("run_id") != value["run_id"] or certificate.get("workflow") != value["workflow"]
            or certificate.get("status") != "completed" or not isinstance(certificate.get("repos"), dict)
            or set(certificate["repos"]) != set(value["repos"])
            or not isinstance(certificate.get("artifact_hashes"), dict)):
        raise ValueError("Invalid autonomous completion certificate")
    seals = certificate["artifact_hashes"]
    for name, digest in seals.items():
        artifact = Path(name)
        if not artifact.is_absolute() or not isinstance(digest, str):
            raise ValueError("Invalid completion artifact seal")
        runtime.guard(contract, [artifact], inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
        if workflow.guarded_sha(artifact, value) != digest:
            raise ValueError("Completion artifact changed after certification")
    if seals.get(str(contract)) != workflow.guarded_sha(contract, value):
        raise ValueError("Completion certificate does not bind the contract")
    pending_archive_reconciliation = False
    for repo in value["repos"]:
        audit = workflow.validate_history(str(contract), repo, inherited_policy=inherited_policy,
                                          expected_sha256=expected_contract_sha256)
        events = workflow.history(contract.parent / repo, value)
        if not events or events[-1][2].get("status") != "verified":
            raise ValueError("Completion repository is not verified")
        state_path, latest = events[-1][1:]
        entry = certificate["repos"][repo]
        if (not isinstance(entry, dict) or entry.get("state_path") != str(state_path)
                or audit.get("state_sha256") != seals.get(str(state_path))
                or any(seals.get(name) != digest for name, digest in latest.get("artifact_hashes", {}).items())):
            raise ValueError("Completion certificate does not bind current repository history")
        scope = sorted(set(latest.get("scope", [])) | set(latest.get("source_scope", [])))
        final = workflow.fresh(value, repo, latest["source_manifest"], scope, latest.get("excludes", []))
        pending_archive_reconciliation |= bool(workflow.fresh_non_git_inventory(
            value, repo, latest, allow_pending_archive=value.get("workflow") == "ship"))
        if entry.get("source_fingerprint") != final["fingerprint"]:
            raise ValueError("Completion source changed after certification")
        if (value.get("workflow") == "fix" and value.get("acceptance", {}).get("mode") == "scenario-probe"
                and repo in value["acceptance"]["scenario_probes"]):
            delivery, _ = workflow.deliverable_binding(value, repo, latest.get("deliverable_manifest_path"))
            scenario_paths = workflow.assessment(value, repo, latest["assessment_path"], final,
                workflow.manifest(value, repo, latest["initial_manifest"]), delivery=delivery)
            if any(seals.get(name) != workflow.guarded_sha(name, value) for name in scenario_paths):
                raise ValueError("Completion scenario evidence is not sealed")
        if value.get("deliverables", {}).get(repo):
            deliveries = workflow.delivery_status(value, repo, latest)
            if any(item.get("status") != "verified" for item in deliveries):
                raise ValueError("Completion deliverables are no longer verified")
        if value.get("external_stores") or value.get("telemetry_policy", {}).get("local_input_binding_required"):
            inputs = workflow.check_input_status(value, repo, latest)
            if any(item.get("status") != "verified" for item in inputs):
                raise ValueError("Completion check inputs are no longer verified")
        if any(item.get("consumer") == repo for item in value.get("repo_handoffs", [])):
            handoff_paths = workflow.validate_repo_handoff_consumption(value, repo, latest)
            if any(seals.get(name) != workflow.guarded_sha(name, value) for name in handoff_paths):
                raise ValueError("Completion handoff is not sealed")
    if value.get("external_stores"):
        workflow.confirm_completion_versions(value, certificate["repos"])
    if value["workflow"] == "ship":
        if value.get("_archive"):
            archived = workflow.verify_archived_plan(contract, value)
            if archived.get("status") == "archived":
                return {"status": "completed", "archive_status": "archived", "archive_path": archived["archive_path"],
                        "publication_path": archived["publication_path"], "certificate_path": str(path)}
            return {"status": "blocked", "stage": "archive-recovery", "reason": "Archive publication requires recovery",
                    "certificate_path": str(path)}
        if pending_archive_reconciliation:
            return {"status": "blocked", "stage": "archive", "reason": "Archive metadata changed; independent review must reconcile it",
                    "certificate_path": str(path)}
        scoped = archive_review.scope_status(contract, value, workflow.guarded_sha(path, value))
        if scoped is not None:
            return scoped
        return {"status": "blocked", "stage": "archive", "reason": "Whole-plan coverage review and archival are pending",
                "certificate_path": str(path)}
    return {"status": "completed", "certificate_path": str(path)}
