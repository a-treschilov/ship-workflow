"""Build read-only summaries of lifecycle state and evidence."""

import hashlib
import json
from pathlib import Path
from typing import Any, NamedTuple


class DigestAccess(NamedTuple):
    GateFixLineage: Any
    REVIEW_FIX_BUDGET: Any
    TERMINAL: Any
    TRANSITIONS: Any
    absolute_file: Any
    artifact_reference: Any
    assessment: Any
    bound: Any
    budget_continuity: Any
    check_event_seals: Any
    check_input_status: Any
    check_set: Any
    checked_slice_schedule: Any
    collect_setup_replacements: Any
    contract: Any
    criteria_for: Any
    delivery_status: Any
    digest: Any
    guard_path: Any
    guarded_bytes: Any
    guarded_exists: Any
    guarded_load: Any
    guarded_names: Any
    guarded_resolve: Any
    has_bound_pre_review: Any
    historical_budget_used: Any
    history: Any
    manifest: Any
    matrix: Any
    pending_repo_recovery: Any
    pending_slice_repo_recovery: Any
    prior_lifecycle_event: Any
    read_policy: Any
    replacement_chain: Any
    repo_read_excludes: Any
    repo_recovery_reservation_status: Any
    require: Any
    review_budget: Any
    scope_amendment: Any
    staged_deliverables: Any
    state: Any
    timestamp: Any
    with_read_policy: Any


def digest(contract_path, repo, verbose=False, *, access, inherited_policy=(), expected_sha256=None):
    """Read-only status and proof digest for one repo; never writes run artifacts."""
    GateFixLineage = access.GateFixLineage
    REVIEW_FIX_BUDGET = access.REVIEW_FIX_BUDGET
    TERMINAL = access.TERMINAL
    TRANSITIONS = access.TRANSITIONS
    absolute_file = access.absolute_file
    artifact_reference = access.artifact_reference
    assessment = access.assessment
    bound = access.bound
    budget_continuity = access.budget_continuity
    check_event_seals = access.check_event_seals
    check_input_status = access.check_input_status
    check_set = access.check_set
    checked_slice_schedule = access.checked_slice_schedule
    collect_setup_replacements = access.collect_setup_replacements
    contract = access.contract
    criteria_for = access.criteria_for
    delivery_status = access.delivery_status
    guard_path = access.guard_path
    guarded_bytes = access.guarded_bytes
    guarded_exists = access.guarded_exists
    guarded_load = access.guarded_load
    guarded_names = access.guarded_names
    guarded_resolve = access.guarded_resolve
    has_bound_pre_review = access.has_bound_pre_review
    historical_budget_used = access.historical_budget_used
    history = access.history
    manifest = access.manifest
    matrix = access.matrix
    pending_repo_recovery = access.pending_repo_recovery
    prior_lifecycle_event = access.prior_lifecycle_event
    read_policy = access.read_policy
    replacement_chain = access.replacement_chain
    repo_recovery_reservation_status = access.repo_recovery_reservation_status
    require = access.require
    review_budget = access.review_budget
    scope_amendment = access.scope_amendment
    staged_deliverables = access.staged_deliverables
    state = access.state
    timestamp = access.timestamp
    with_read_policy = access.with_read_policy
    contract_display = (state.guard_excluded_paths(Path(contract_path), inherited_policy, pinned=True)
                        if inherited_policy else Path(contract_path).resolve())
    summary = {"repo": repo, "run_id": None, "status": "ok", "current_status": None,
               "next_transitions": [], "remaining_findings": [],
               "artifacts": {"contract": str(contract_display),
                             "state": None, "review": None, "assessment": None,
                             "telemetry_count": 0, "sealed_count": 0},
               "checks": {}, "review_budget": None, "gate_fix_budget": None}
    errors = {}
    try:
        if inherited_policy or expected_sha256 is not None:
            path = state.guard_excluded_paths(Path(contract_path), inherited_policy, pinned=bool(inherited_policy))
            if not inherited_policy:
                path = path.resolve()
            with state.capture_open(path) as handle:
                content = handle.read()
            require(expected_sha256 is None or hashlib.sha256(content).hexdigest() == expected_sha256,
                    "Contract changed before digest")
            raw = json.loads(content)
            raw = with_read_policy(raw, inherited_policy)
        else:
            raw = state.load(absolute_file(contract_path))
        closure_path = guard_path(Path(contract_path).absolute().parent / "setup-replacement.json", raw)
        if guarded_exists(closure_path, raw):
            closure = guarded_load(closure_path, raw)
            successor_path = absolute_file(closure.get("successor_contract_path"), raw)
            successor = with_read_policy(guarded_load(successor_path, raw), read_policy(raw))
            replacements = replacement_chain(successor, successor_path)
            require(replacements and guarded_resolve(replacements[0]["contract_path"], raw)
                    == guarded_resolve(Path(contract_path).absolute(), raw),
                    "Invalid replacement successor")
            require(repo in raw.get("repos", []), "Unknown digest repo")
            summary.update(run_id=raw["run_id"], current_status="replaced",
                           setup_replacements=replacements[:1])
            summary["checks"]["replacement"] = "passed"
            return summary
        value = (contract(contract_path, inherited_policy=inherited_policy, expected_sha256=expected_sha256)
                 if inherited_policy or expected_sha256 is not None else contract(contract_path))
        summary["run_id"] = value["run_id"]
        if value.get("_setup_replacements"):
            summary["setup_replacements"] = value["_setup_replacements"]
        require(repo in value["repos"], "Unknown digest repo")
        summary["checks"]["contract"] = "passed"
    except (ValueError, OSError, KeyError, TypeError) as error:
        summary["checks"]["contract"] = "failed"
        summary["status"] = "failed"
        summary["errors"] = {"contract": str(error)}
        return summary
    directory = Path(contract_path).parent / repo
    try:
        events = history(directory, value)
        inherited = {}
        for _, _, event in events:
            bound(value, repo, event)
            check_event_seals(value, repo, event, inherited)
            inherited = event.get("artifact_hashes", {})
        resolved_event_paths = [str(guarded_resolve(path, value)) for _, path, _ in events]
        summary["checks"]["history"] = "passed"
    except (ValueError, OSError, KeyError, TypeError) as error:
        summary["checks"]["history"] = "failed"
        summary["status"] = "failed"
        summary["errors"] = {"history": str(error)}
        return summary
    telemetry = Path(contract_path).parent / "telemetry"
    try:
        if read_policy(value):
            telemetry_paths = sorted(str(guarded_resolve(telemetry / name, value))
                                     for name in guarded_names(telemetry, value) if name.endswith(".json"))
        else:
            telemetry_paths = (sorted(str(path.resolve()) for path in telemetry.glob("*.json"))
                               if telemetry.is_dir() else [])
    except (ValueError, OSError, KeyError, TypeError) as error:
        telemetry_paths = []
        summary["status"] = "failed"
        summary["checks"]["telemetry"] = "failed"
        errors["telemetry"] = str(error)
    sealed = set()
    for _, _, event in events:
        sealed.update(event.get("artifact_hashes", {}))
    latest = events[-1][2] if events else None
    latest_path = events[-1][1] if events else None
    summary["artifacts"].update({
        "state": resolved_event_paths[-1] if latest_path else None,
        "review": (latest or {}).get("review_path"),
        "assessment": (latest or {}).get("assessment_path"),
        "telemetry_count": len(telemetry_paths),
        "sealed_count": len(sealed),
    })
    if latest_path:
        try:
            state_bytes = guarded_bytes(latest_path, value)
            require(json.loads(state_bytes) == latest, "Latest state changed during digest")
            summary["artifacts"]["state_sha256"] = hashlib.sha256(state_bytes).hexdigest()
        except (ValueError, OSError, KeyError, TypeError) as error:
            summary["status"] = "failed"
            errors["state"] = str(error)
    status = latest.get("status") if latest else "uninitialized"
    summary["current_status"] = status
    if value.get("deliverables", {}).get(repo):
        summary["deliverables"] = delivery_status(value, repo, latest)
        if any(row["status"] == "stale" for row in summary["deliverables"]):
            summary["status"] = "failed"
            errors["deliverables"] = "A published deliverable differs from its bound version"
    try:
        if latest and (value.get("external_stores") or value.get("telemetry_policy", {}).get("local_input_binding_required")):
            summary["check_inputs"] = check_input_status(value, repo, latest)
            if any(row["status"] == "stale" for row in summary["check_inputs"]):
                summary["status"] = "failed"
                errors["check_inputs"] = "A check input differs from its bound version"
        declaration = value.get("slice_schedules", {}).get(repo)
        if declaration and has_bound_pre_review(value, repo):
            schedule, _ = checked_slice_schedule(value, repo, declaration["path"])
            summary["slices"] = {}
            for item in schedule["slices"]:
                slice_events = history(directory / "slices" / item["id"], value)
                current = slice_events[-1][2] if slice_events else {}
                summary["slices"][item["id"]] = {"status": current.get("status", "pending"),
                                                 "deliverables": delivery_status(value, repo, current, slice_item=item),
                                                 "check_inputs": check_input_status(value, repo, current)}
            if any(row["status"] == "stale" for section in summary["slices"].values()
                   for row in section["deliverables"] + section["check_inputs"]):
                summary["status"] = "failed"
                errors["slices"] = "A slice has stale published deliverables or check inputs"
    except (ValueError, OSError, KeyError, TypeError) as error:
        summary["status"] = "failed"
        errors["bindings"] = str(error)
    try:
        lineage = GateFixLineage(value, repo)
        limit, grants = review_budget(events, contract_path, value, repo, gate_lineage=lineage)
        replacements = collect_setup_replacements(value, contract_path, repo, lineage=lineage)
        if replacements:
            summary["setup_replacements"] = replacements
        summary["gate_fix_budget"] = lineage.summary((latest or {}).get("gate_fix_count", 0))
        used = latest.get("review_fix_count", 0) if latest else 0
        continuity = budget_continuity(value, repo, contract_path)
        carried_over = continuity["used_passes"] if continuity else historical_budget_used(grants)
        budget_summary = {"limit": limit, "used": used,
                          "remaining": max(0, limit - used), "grants": len(grants)}
        reservation = pending_repo_recovery(contract_path, value, repo, events)
        slice_reservation = (access.pending_slice_repo_recovery(contract_path, repo, inherited_policy=inherited_policy,
                                                                 expected_sha256=expected_sha256)
                             if inherited_policy or expected_sha256 is not None
                             else access.pending_slice_repo_recovery(contract_path, repo))
        require(not (reservation and slice_reservation), "Competing repo repair reservations")
        if reservation:
            budget_summary.update(repo_recovery_reservation_status(contract_path, value, reservation))
            budget_summary["remaining"] = max(0, budget_summary["remaining"] - 1)
        if slice_reservation:
            budget_summary.update(reserved_passes=1, reserved_slice_recovery_path=slice_reservation["path"])
            budget_summary["remaining"] = max(0, budget_summary["remaining"] - 1)
        if carried_over:
            budget_summary.update({"historical_used": carried_over,
                                   "cumulative_used": carried_over + used})
        if continuity:
            budget_summary["continuity"] = continuity
        summary["review_budget"] = budget_summary
        if verbose:
            summary["review_budget"]["grant_details"] = grants
        summary["checks"]["budget"] = "passed"
    except (ValueError, OSError, KeyError, TypeError) as error:
        summary["checks"]["budget"] = "failed"
        summary["status"] = "failed"
        errors["budget"] = str(error)
    if status == "uninitialized":
        summary["next_transitions"] = ["initialized"]
    elif status == "capped" and len(events) >= 2 and prior_lifecycle_event(events)[2].get("status"):
        summary["next_transitions"] = sorted({prior_lifecycle_event(events)[2]["status"]} | TERMINAL)
        if (prior_lifecycle_event(events)[2].get("status") == "needs-fix" and latest.get("review_fix_count", 0)
                >= latest.get("review_fix_limit", REVIEW_FIX_BUDGET)):
            summary["next_transitions"].append("reviewed-with-findings")
    else:
        summary["next_transitions"] = sorted(TRANSITIONS.get(status, set()) | TERMINAL)
    context = latest
    if latest and latest.get("status") == "capped" and len(events) >= 2:
        context = prior_lifecycle_event(events)[2]
    review_path = context.get("review_path") if context else None
    if review_path:
        try:
            review_record = guarded_load(absolute_file(review_path, value), value)
            review_state = next((event for _, _, event in reversed(events)
                                 if event.get("review_path") == review_path
                                 and event.get("status") in {"needs-fix", "reviewed"}
                                 and not event.get("budget_grant_applied") and not event.get("deferral_applied")
                                 and not event.get("fix_requirement_amendment_applied") and not event.get("is_continuation")), None)
            require(review_state is not None, "Review has no recorded source state")
            review_manifest = manifest(value, repo, review_state["source_manifest"])
            prior = [guarded_load(absolute_file(e[2]["review_path"], value), value) for e in events
                     if e[2].get("status") in {"needs-fix", "reviewed"}
                     and not e[2].get("budget_grant_applied")
                     and not e[2].get("deferral_applied")
                     and e[2].get("review_path") and e[2]["review_path"] != review_path]
            state.findings(review_record, repo, review_record.get("round"), review_manifest, prior)
            summary["remaining_findings"] = sorted(item["id"] for item in review_record.get("findings", []))
            summary["checks"]["findings"] = "passed" if summary["remaining_findings"] else "empty"
            if verbose:
                summary["findings"] = review_record.get("findings", [])
        except (ValueError, OSError, KeyError, TypeError) as error:
            summary["checks"]["findings"] = "failed"
            summary["status"] = "failed"
            errors["findings"] = str(error)
    else:
        summary["checks"]["findings"] = "empty"
    evidence = {}
    if latest:
        try:
            final = manifest(value, repo, latest["source_manifest"])
            initial = manifest(value, repo, latest["initial_manifest"])
            additions = value.get("_fix_amendments", [])
            def artifact_state(field):
                certified = {"matrix_path": {"implemented", "pre-review-passed"},
                             "pre_review_evidence_paths": {"pre-review-passed"}}
                if field in certified:
                    match = next((event for _, _, event in reversed(events)
                                  if event.get(field) == latest.get(field)
                                  and event.get("status") in certified[field]), None)
                    if match is not None:
                        return match
                return next((event for _, _, event in events if event.get(field) == latest.get(field)), latest)
            def artifact_contract(field):
                source = artifact_state(field)
                applicable = [item for item in additions if timestamp(item["at"]) <= timestamp(source["at"])]
                excluded = {criterion["id"] for item in additions if item not in applicable
                            for criterion in item["criteria"]}
                return {**value, "criteria": [item for item in value["criteria"] if item["id"] not in excluded],
                        "_fix_amendments": applicable}
            if latest.get("matrix_path"):
                matrix_state = artifact_state("matrix_path")
                matrix_manifest = manifest(value, repo, matrix_state["source_manifest"])
                matrix(artifact_contract("matrix_path"), repo, latest["matrix_path"], matrix_manifest)
                evidence["matrix"] = ("passed" if state.same_source(matrix_manifest, final, access.repo_read_excludes(value, repo))
                                      else "pending")
            delivery = None
            if latest.get("deliverable_manifest_path") and staged_deliverables(value, repo):
                delivery = artifact_reference(latest["deliverable_manifest_path"], value)
            if latest.get("pre_review_evidence_paths"):
                check_state = artifact_state("pre_review_evidence_paths")
                check_manifest = manifest(value, repo, check_state["source_manifest"])
                check_delivery = (artifact_reference(check_state["deliverable_manifest_path"], value)
                                  if check_state.get("deliverable_manifest_path") and staged_deliverables(value, repo)
                                  else None)
                check_set(value, repo, "pre_review_checks", latest["pre_review_evidence_paths"], check_manifest,
                          delivery=check_delivery)
                evidence["pre_review_checks"] = ("passed" if state.same_source(check_manifest, final, access.repo_read_excludes(value, repo))
                                                 else "pending")
            if latest.get("gate_evidence_paths"):
                check_set(value, repo, "required_gates", latest["gate_evidence_paths"], final, delivery=delivery)
                evidence["required_gates"] = "passed"
            if latest.get("assessment_path"):
                assessment(artifact_contract("assessment_path"), repo, latest["assessment_path"], final, initial,
                           delivery=delivery)
                evidence["assessment"] = "passed"
            if latest.get("scope_amendment_path"):
                scope_amendment(contract_path, value, repo, latest["scope_amendment_path"], events, initial)
                evidence["scope_amendment"] = "passed"
            if status in {"implemented", "edited-unverified"}:
                evidence["pre_review_checks"] = "pending"
            summary["checks"]["evidence"] = ("pending" if "pending" in evidence.values()
                                                else "passed" if evidence else "empty")
            assessed = artifact_contract("assessment_path") if latest.get("assessment_path") else {"criteria": []}
            assessed_ids = {item["id"] for item in assessed["criteria"]}
            added_ids = {criterion["id"] for item in additions for criterion in item["criteria"]}
            pending = sorted(item["id"] for item in criteria_for(value, repo)
                             if item["id"] in added_ids and item["id"] not in assessed_ids)
            if pending and additions:
                summary["pending_requirements"] = pending
                summary["checks"]["evidence"] = "pending"
        except (ValueError, OSError, KeyError, TypeError) as error:
            summary["checks"]["evidence"] = "failed"
            summary["status"] = "failed"
            errors["evidence"] = str(error)
    else:
        summary["checks"]["evidence"] = "empty"
    if verbose:
        summary["evidence"] = evidence
        summary["artifacts"]["states"] = resolved_event_paths
        summary["artifacts"]["sealed"] = sorted(sealed)
        summary["artifacts"]["telemetry"] = telemetry_paths
        summary["events"] = [{"path": path, "status": event.get("status"),
                              "artifacts": len(event.get("artifact_hashes", {}))}
                             for path, (_, _, event) in zip(resolved_event_paths, events)]
    if errors:
        summary["errors"] = errors
    return summary


def digest_all_repos(contract_path, verbose=False, *, access):
    """Read-only digest for every repo in the contract in one process; never writes run artifacts."""
    absolute_file = access.absolute_file
    contract = access.contract
    digest = access.digest
    guard_path = access.guard_path
    guarded_exists = access.guarded_exists
    state = access.state
    result = {"run_id": None, "status": "failed", "repos": {}, "checks": {}, "summary": {}}
    try:
        raw = state.load(absolute_file(contract_path))
        closed = guarded_exists(guard_path(Path(contract_path).absolute().parent / "setup-replacement.json", raw), raw)
        value = raw if closed else contract(contract_path)
    except (ValueError, OSError, KeyError, TypeError) as error:
        result["checks"]["contract"] = "failed"
        result["errors"] = {"contract": str(error)}
        return result
    result["run_id"] = value["run_id"]
    result["checks"]["contract"] = "passed"
    repos = value["repos"]
    failed = []
    for repo in repos:
        summary = digest(contract_path, repo, verbose)
        if verbose:
            result["repos"][repo] = summary
        else:
            result["repos"][repo] = {key: summary[key] for key in
                                     ("status", "current_status", "next_transitions",
                                      "remaining_findings", "artifacts", "checks", "review_budget", "gate_fix_budget",
                                      "setup_replacements", "deliverables", "check_inputs", "slices",
                                      "pending_requirements")
                                     if key in summary}
            if "errors" in summary:
                result["repos"][repo]["errors"] = summary["errors"]
        if summary.get("status") != "ok":
            failed.append(repo)
    result["status"] = "ok" if not failed else "failed"
    result["checks"]["repos_ok"] = len(repos) - len(failed)
    result["checks"]["repos_failed"] = len(failed)
    result["checks"]["failed_repos"] = failed
    result["summary"] = {"total_repos": len(repos), "passed_repos": len(repos) - len(failed),
                         "failed_repos": len(failed)}
    return result
