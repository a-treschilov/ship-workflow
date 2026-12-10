"""Inspect the review budget bound to the latest lifecycle state."""

from typing import Any, NamedTuple


class ReviewBudgetStatusAccess(NamedTuple):
    GateFixLineage: Any
    SLICE_REVIEW_FIX_BUDGET: Any
    absolute_file: Any
    bound: Any
    budget_continuity: Any
    check_event_seals: Any
    check_related_budgets: Any
    contract: Any
    guarded_load: Any
    guarded_sha: Any
    historical_budget_used: Any
    history: Any
    manifest: Any
    pending_repo_recovery: Any
    pending_slice_repo_recovery: Any
    pending_slice_plan_gap: Any
    pending_slice_recovery: Any
    prior_lifecycle_event: Any
    read_policy: Any
    repo_read_excludes: Any
    repo_recovery_reservation_status: Any
    require: Any
    review_budget: Any
    slice_schedule: Any
    source_names: Any
    state: Any


def review_budget_status(contract_path, repo, slice_id=None, *, access):
    """Read-only pre-dispatch budget check bound to the repo's latest immutable state."""
    GateFixLineage = access.GateFixLineage
    SLICE_REVIEW_FIX_BUDGET = access.SLICE_REVIEW_FIX_BUDGET
    absolute_file = access.absolute_file
    bound = access.bound
    budget_continuity = access.budget_continuity
    check_event_seals = access.check_event_seals
    check_related_budgets = access.check_related_budgets
    contract = access.contract
    guarded_load = access.guarded_load
    guarded_sha = access.guarded_sha
    historical_budget_used = access.historical_budget_used
    history = access.history
    manifest = access.manifest
    pending_repo_recovery = access.pending_repo_recovery
    pending_slice_recovery = access.pending_slice_recovery
    prior_lifecycle_event = access.prior_lifecycle_event
    read_policy = access.read_policy
    repo_read_excludes = access.repo_read_excludes
    repo_recovery_reservation_status = access.repo_recovery_reservation_status
    require = access.require
    review_budget = access.review_budget
    slice_schedule = access.slice_schedule
    source_names = access.source_names
    state = access.state
    contract_file = absolute_file(contract_path)
    value = contract(contract_file)
    require(repo in value["repos"], "Unknown review-budget repo")
    check_related_budgets(value, repo, contract_file)
    directory = contract_file.parent / repo
    if slice_id is not None:
        schedules = value.get("slice_schedules", {})
        require(repo in schedules, "Repository has no slice schedule")
        plan = slice_schedule(contract_file, repo, schedules[repo]["path"])
        require(any(slice_id in group for group in plan["groups"]), "Unknown slice")
        directory = directory / "slices" / slice_id
    events = history(directory, value)
    require(events, "No lifecycle history")
    inherited = {}
    for _, path, event in events:
        bound(value, repo, event)
        if slice_id is not None:
            require(event.get("slice_id") == slice_id and event.get("schedule_sha256") == plan["schedule_sha256"],
                    "Slice history belongs to a different slice or schedule")
        check_event_seals(value, repo, event, inherited)
        inherited = event.get("artifact_hashes", {})
    lineage = GateFixLineage(value, repo) if slice_id is None else None
    limit, grants = (review_budget(events, contract_file, value, repo, gate_lineage=lineage) if slice_id is None
                     else (events[-1][2].get("review_fix_limit", SLICE_REVIEW_FIX_BUDGET), []))
    latest_path, latest = events[-1][1:]
    scope = (sorted(set(latest.get("scope", [])) | set(latest.get("source_scope", [])))
             if slice_id is None else latest.get("touched", []))
    current = state.capture(value["repo_paths"][repo], scope, latest.get("excludes", []),
                            repo_read_excludes(value, repo), policies=read_policy(value))
    recorded = manifest(value, repo, latest["source_manifest"])
    changed = sorted(source_names(value, repo).changed(recorded, current, missing=state.MISSING))
    source_matches = not changed and recorded["head"] == current["head"]
    context = latest
    if latest.get("status") == "capped" and len(events) >= 2:
        context = prior_lifecycle_event(events)[2]
    elif (latest.get("status") == "blocked" and len(events) >= 2
          and events[-2][2].get("status") == "needs-fix"
          and latest.get("review_path") == events[-2][2].get("review_path")):
        context = events[-2][2]
    findings = []
    review_path = context.get("review_path")
    recovery = pending_slice_recovery(events) if slice_id is None else None
    if review_path and (context.get("status") == "needs-fix" or recovery):
        findings = guarded_load(absolute_file(review_path, value), value)["findings"]
    active_ids = set(context.get("deferred_finding_ids", []))
    actionable = [item for item in findings if item["id"] not in active_ids]
    used = latest.get("review_fix_count", 0)
    historical_used = historical_budget_used(grants)
    result = {"run_id": value["run_id"], "repo": repo, "state_path": str(latest_path),
            "state_sha256": guarded_sha(latest_path, value), "latest_status": latest["status"],
            "limit": limit, "used_passes": used, "remaining_passes": max(0, limit - used),
            "exhausted": used >= limit, "open_finding_ids": sorted(item["id"] for item in findings),
            "open_findings": findings,
            "repair_finding_ids": sorted(item["id"] for item in actionable),
            "deferred_finding_ids": sorted(active_ids),
            "findings_by_severity": {severity: sum(item.get("severity") == severity for item in findings)
                                     for severity in ("Critical", "Warning", "Suggestion")},
            "source_matches_state": source_matches, "changed_source_paths": changed,
            "grants": grants, "status": "valid"}
    if slice_id is None:
        reservation = pending_repo_recovery(contract_file, value, repo, events)
        slice_reservation = access.pending_slice_repo_recovery(contract_file, repo)
        gap_reservation = access.pending_slice_plan_gap(contract_file, repo)
        require(sum(bool(item) for item in (reservation, slice_reservation, gap_reservation)) <= 1,
                "Competing repo repair reservations")
        if reservation:
            result.update(repo_recovery_reservation_status(contract_file, value, reservation))
            result["remaining_passes"] = max(0, result["remaining_passes"] - 1)
            result["exhausted"] = result["remaining_passes"] == 0
        if slice_reservation:
            result.update(reserved_passes=1, reserved_slice_recovery_path=slice_reservation["path"])
            result["remaining_passes"] = max(0, result["remaining_passes"] - 1)
            result["exhausted"] = result["remaining_passes"] == 0
        if gap_reservation:
            result.update(reserved_passes=1, reserved_slice_plan_gap_path=gap_reservation["path"])
            result["remaining_passes"] = max(0, result["remaining_passes"] - 1)
            result["exhausted"] = result["remaining_passes"] == 0
    if slice_id is not None:
        result["slice_id"] = slice_id
    elif latest["status"] == "needs-fix" and not source_matches and repo in value.get("slice_schedules", {}):
        result["next_step"] = (
            "HEAD changed since the repo review. Reconcile HEAD before recovery."
            if recorded["head"] != current["head"] else
            "For authorized and reaccepted slice repairs, run slice-gate and submit slice_repair_recovery_path "
            "via transition. Follow the repo review fix recovery procedure in PROTOCOL.md."
            + (" A user-approved budget grant bound to the recovery is required." if used >= limit else ""))
    if lineage is not None:
        result["gate_fix_budget"] = lineage.summary(latest.get("gate_fix_count", 0))
    continuity = budget_continuity(value, repo, contract_file, slice_id)
    if continuity:
        result.update({"historical_used_passes": continuity["used_passes"],
                       "historical_effective_limit": continuity["effective_limit"],
                       "cumulative_used_passes": continuity["used_passes"] + used,
                       "continuity": continuity})
    if historical_used:
        result.update({"historical_used_passes": historical_used,
                       "cumulative_used_passes": historical_used + used})
    return result
