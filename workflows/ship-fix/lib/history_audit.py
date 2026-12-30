"""Audit recorded lifecycle histories."""

import hashlib
import json
from typing import Any, NamedTuple


class HistoryAuditAccess(NamedTuple):
    GateFixLineage: Any
    REVIEW_FIX_BUDGET: Any
    TERMINAL: Any
    TRANSITIONS: Any
    VERSION: Any
    absolute_file: Any
    accept_review_findings: Any
    applied_findings: Any
    audit_agent_implementation: Any
    audit_agent_repair: Any
    audit_agent_gate_repair: Any
    audit_agent_review: Any
    audit_agent_assessment: Any
    audit_agent_matrix_refresh: Any
    audit_autonomy_scope: Any
    audit_non_git_inventory: Any
    audit_git_worktree_inventory: Any
    audit_static_preflight: Any
    audit_review_deferral: Any
    bound: Any
    budget_continuity: Any
    check_event_seals: Any
    check_seals: Any
    continuity_declarations: Any
    event_manifest: Any
    fix_amendment_records: Any
    gate_budget_certificate: Any
    guard_path: Any
    guarded_load: Any
    guarded_resolve: Any
    guarded_sha: Any
    historical_budget_used: Any
    history: Any
    manifest: Any
    prior_lifecycle_event: Any
    read_policy: Any
    recorded_binding_recheck: Any
    replacement_chain: Any
    repo_history: Any
    require: Any
    reserve_predecessors: Any
    review_budget: Any
    scope_amendment: Any
    slice_repair_recovery: Any
    slice_plan_gap_recovery: Any
    slice_failed_check_recovery: Any
    slicer: Any
    state: Any
    validate_repo_finding_freshness: Any
    validate_repo_handoff_consumption: Any
    validate_repo_partial_retry: Any
    validate_autonomy: Any
    with_read_policy: Any


def validate_history(contract_path, repo, visited_contracts=None, read_excludes=(), *, inherited_policy=(), lineage_cache=None, lineage_out=None, verified_out=None, _candidate=None, _snapshot=None, expected_sha256=None, access):
    """Audit immutable lifecycle state and grant chains without recapturing today's source."""
    GateFixLineage = access.GateFixLineage
    REVIEW_FIX_BUDGET = access.REVIEW_FIX_BUDGET
    TERMINAL = access.TERMINAL
    TRANSITIONS = access.TRANSITIONS
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    accept_review_findings = access.accept_review_findings
    applied_findings = access.applied_findings
    audit_review_deferral = access.audit_review_deferral
    bound = access.bound
    budget_continuity = access.budget_continuity
    check_event_seals = access.check_event_seals
    check_seals = access.check_seals
    continuity_declarations = access.continuity_declarations
    event_manifest = access.event_manifest
    fix_amendment_records = access.fix_amendment_records
    gate_budget_certificate = access.gate_budget_certificate
    guard_path = access.guard_path
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    historical_budget_used = access.historical_budget_used
    history = access.history
    manifest = access.manifest
    prior_lifecycle_event = access.prior_lifecycle_event
    read_policy = access.read_policy
    recorded_binding_recheck = access.recorded_binding_recheck
    replacement_chain = access.replacement_chain
    repo_history = access.repo_history
    require = access.require
    reserve_predecessors = access.reserve_predecessors
    review_budget = access.review_budget
    scope_amendment = access.scope_amendment
    sha = lambda path: guarded_sha(path, value)
    slice_repair_recovery = access.slice_repair_recovery
    slice_plan_gap_recovery = access.slice_plan_gap_recovery
    slicer = access.slicer
    state = access.state
    validate_repo_finding_freshness = access.validate_repo_finding_freshness
    validate_repo_partial_retry = access.validate_repo_partial_retry
    with_read_policy = access.with_read_policy
    if lineage_cache is None:
        lineage_cache = {}
    contract_file = absolute_file(contract_path, {"_read_policy": inherited_policy})
    visited = set(visited_contracts or ())
    identity = guarded_resolve(contract_file, {"_read_policy": inherited_policy})
    require(identity not in visited,
            "Historical budget reference cycle/current-run ancestry detected")
    visited.add(identity)
    if expected_sha256 is not None:
        path = state.guard_excluded_paths(contract_file, inherited_policy, pinned=bool(inherited_policy))
        if not inherited_policy:
            path = path.resolve()
        with state.capture_open(path) as handle:
            content = handle.read()
        require(hashlib.sha256(content).hexdigest() == expected_sha256, "Historical contract changed before audit")
        value = json.loads(content)
    else:
        value = guarded_load(contract_file, {"_read_policy": inherited_policy})
    require(isinstance(value, dict) and value.get("schema_version") == VERSION
            and value.get("workflow") in {"ship", "fix"}, "Invalid historical workflow contract")
    require(contract_file.parent.name == value.get("run_id"), "Contract/run directory mismatch")
    require(repo in value.get("repos", []), "Unknown historical repo")
    access.validate_autonomy(value)
    if read_excludes:
        inherited_policy = (*inherited_policy, (value["repo_paths"][repo], read_excludes))
    value = with_read_policy(value, inherited_policy)
    if expected_sha256 is not None:
        value["_expected_contract_sha256"] = expected_sha256
    guard_path(contract_file, value)
    fix_registrations = fix_amendment_records(contract_file, value)
    registration_states = {item["state_path"] for item in fix_registrations}
    require("slicer_draft" not in value, "Slicer draft is not a lifecycle contract")
    if value["workflow"] == "ship":
        slicer.validate_binding(state, contract_file, value, read_policy(value), historical=True)
    if value.get("setup_replacement") is not None:
        replacement_chain(value, contract_file)
        pending = reserve_predecessors(value, contract_file, guarded_sha(contract_file, value), value,
                                       lineage_cache=lineage_cache)
        require(not pending, "Predecessor reservation is missing")
    continuity, _ = continuity_declarations(value, historical=True)
    directory = contract_file.parent / state.relative_path(repo)
    if _snapshot is None:
        events = history(directory, value)
        state_hashes = None
    else:
        require(_candidate is None, "A prospective state cannot use a history snapshot")
        events = [(number, directory / path.name, record) for number, path, record, _ in _snapshot]
        state_hashes = {str(directory / path.name): digest for _, path, _, digest in _snapshot}
    require(events, "No lifecycle history")
    require(events[0][2].get("status") == "initialized", "Historical lifecycle must start initialized")
    if _candidate is not None:
        sequence, event_path, record = _candidate
        require(sequence == len(events) + 1 and event_path == contract_file.parent / repo / f"state-{sequence}.json"
                and not event_path.exists() and record.get("budget_grant_applied") is True,
                "Invalid prospective grant state")
        events.append(_candidate)
    transition_audit = repo_history.TransitionAuditAccess(
        absolute_file=absolute_file,
        accept_review_findings=accept_review_findings,
        audit_review_deferral=audit_review_deferral,
        guarded_load=guarded_load,
        manifest=manifest,
        prior_lifecycle_event=prior_lifecycle_event,
        recorded_binding_recheck=recorded_binding_recheck,
        require=require,
        sha=sha)
    expected_gate_fixes = repo_history.audit_transition_counters(
        contract_file, value, repo, events, registration_states, access=transition_audit, state=state,
        transitions=TRANSITIONS, terminal=TERMINAL, review_limit=REVIEW_FIX_BUDGET)
    recovery_audit = repo_history.RecoveryAuditAccess(
        applied_findings=applied_findings,
        audit_agent_implementation=access.audit_agent_implementation,
        audit_agent_repair=access.audit_agent_repair,
        audit_agent_gate_repair=access.audit_agent_gate_repair,
        audit_agent_review=access.audit_agent_review,
        audit_agent_assessment=access.audit_agent_assessment,
        audit_agent_matrix_refresh=access.audit_agent_matrix_refresh,
        audit_autonomy_scope=access.audit_autonomy_scope,
        audit_non_git_inventory=access.audit_non_git_inventory,
        audit_git_worktree_inventory=access.audit_git_worktree_inventory,
        audit_static_preflight=access.audit_static_preflight,
        bound=bound,
        check_event_seals=check_event_seals,
        event_manifest=event_manifest,
        guarded_load=guarded_load,
        require=require,
        slice_repair_recovery=slice_repair_recovery,
        slice_plan_gap_recovery=slice_plan_gap_recovery,
        slice_failed_check_recovery=access.slice_failed_check_recovery,
        validate_repo_finding_freshness=validate_repo_finding_freshness,
        validate_repo_partial_retry=validate_repo_partial_retry)
    verified_seals = repo_history.audit_recovery_seals(contract_file, value, repo, events, access=recovery_audit,
                                                        registration_states=registration_states)
    if any(item.get("consumer") == repo for item in value.get("repo_handoffs", [])):
        handoff_value = {**value, "_contract_path": str(contract_file)}
        for _, _, event in events:
            if event.get("status") == "verified":
                paths = access.validate_repo_handoff_consumption(handoff_value, repo, event, current=False)
                seals = event.get("artifact_hashes", {})
                require(all(seals.get(path) == guarded_sha(path, handoff_value) for path in paths),
                        "Historical consumer state does not seal its handoff evidence")
    # A private historical snapshot can predate the run's completion
    # certificate. The later certificate is not evidence available at that
    # boundary; applying it to the prefix would require its verified state to
    # appear before it existed. Full-history audits still validate it.
    certificate = (None if _snapshot is not None and events[-1][2].get("status") != "verified" else
                   gate_budget_certificate(contract_file, value, repo, events, lineage_cache=lineage_cache))
    lineage = GateFixLineage(value, repo, lineage_cache)
    limit, grants = review_budget(events, contract_file, value, repo, visited,
                                  gate_lineage=lineage, certificate=certificate)
    latest = events[-1][2]
    for item in continuity:
        if item.get("repo") == repo and item.get("slice_id") is not None:
            budget_continuity(value, repo, contract_file, item["slice_id"], visited_contracts=visited)
    if latest.get("scope_amendment_path"):
        scope_amendment(contract_path, value, repo, latest["scope_amendment_path"], events,
                        manifest(value, repo, latest["initial_manifest"]))
    check_seals(verified_seals, value)
    if _candidate is not None:
        return
    if verified_out is not None:
        verified_out.update(verified_seals)
    result = {"run_id": value["run_id"], "repo": repo, "latest_status": latest["status"],
            "review_fix_count": latest.get("review_fix_count", 0), "review_fix_limit": limit,
            "state_path": str(events[-1][1]), "state_sha256": (state_hashes[str(events[-1][1])]
                                                                    if state_hashes is not None else sha(events[-1][1])),
            "granted_additional_passes": sum(item["additional_passes"] for item in grants),
            "grants": grants,
            "gate_fix_budget": lineage.summary(expected_gate_fixes),
            "history_sha256": lineage.history_hash(sha(contract_file),
                                                   [(path.name, state_hashes[str(path)] if state_hashes is not None
                                                     else sha(path)) for _, path, _ in events]),
            "states": len(events), "status": "valid"}
    if historical_budget_used(grants):
        result["historical_used_passes"] = historical_budget_used(grants)
    if lineage_out is not None:
        lineage_out.update(lineage.runs)
    return result
