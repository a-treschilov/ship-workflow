"""Audit and prepare predecessor reservations."""

from pathlib import Path

from typing import Any, NamedTuple


class PredecessorReservationsAccess(NamedTuple):
    GateFixLineage: Any
    VERSION: Any
    absolute_file: Any
    applied_findings: Any
    audit_slice_history: Any
    bound: Any
    budget_continuity: Any
    checked_slice_schedule: Any
    collect_predecessor_scopes: Any
    collect_predecessor_telemetry: Any
    event_manifest: Any
    guarded_bytes: Any
    guarded_exists: Any
    guarded_history: Any
    guarded_load: Any
    guarded_resolve: Any
    guarded_sha: Any
    in_scope: Any
    json_bytes: Any
    legacy_repair_evidence: Any
    manifest: Any
    predecessor_phases: Any
    read_policy: Any
    reconcile_legacy_repair: Any
    replacement_chain: Any
    repo_read_excludes: Any
    require: Any
    run_local_evidence_path: Any
    slicer: Any
    source_names: Any
    state: Any
    timestamp: Any
    validate_repo_finding_freshness: Any
    validate_repo_partial_retry: Any
    with_read_policy: Any



def collect_predecessor_scopes(draft, new_path, policy_value, lineage_cache, diagnostics, budget_results, direct_only, *, access):
    """Gather declared and audited predecessor scopes under their inherited read policies."""
    GateFixLineage = access.GateFixLineage
    absolute_file = access.absolute_file
    audit_slice_history = access.audit_slice_history
    budget_continuity = access.budget_continuity
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    read_policy = access.read_policy
    require = access.require
    state = access.state
    with_read_policy = access.with_read_policy
    groups = {}
    replaced = set()
    previous = draft
    inherited = read_policy(draft)
    while previous.get("setup_replacement") is not None:
        link = previous["setup_replacement"]
        source = absolute_file(link.get("contract_path"), {"_read_policy": inherited})
        identity = guarded_resolve(source, {"_read_policy": inherited})
        require(identity not in replaced, "Setup replacement cycle")
        replaced.add(identity)
        previous = with_read_policy(guarded_load(source, {"_read_policy": inherited}), inherited)
        inherited = read_policy(previous)

    def add(source, repo, work_item, contract_hash, state_path, state_hash, history_hash, slice_id, source_policy=None):
        source_policy = source_policy or policy_value
        source = absolute_file(source, source_policy)
        policies = read_policy(source_policy)
        source = state.guard_excluded_paths(source.absolute(), policies, pinned=bool(policies))
        if not policies:
            source = source.resolve()
        state_file = state.guard_excluded_paths(Path(state_path).absolute(), policies, pinned=bool(policies))
        if not policies:
            state_file = state_file.resolve()
        scope = {"slice_id": slice_id, "state_path": str(state_file), "state_sha256": state_hash,
                 "history_sha256": history_hash}
        key = (source, repo, work_item, contract_hash)
        group = groups.setdefault(key, {"scopes": [], "policies": []})
        group["policies"].extend(policies)
        existing = group["scopes"]
        duplicate = next((entry for entry in existing if entry["slice_id"] == slice_id), None)
        require(duplicate is None or duplicate == scope, "Conflicting predecessor scope snapshots")
        if duplicate is None:
            existing.append(scope)

    for item in draft.get("budget_continuity", []):
        repo = item["repo"]
        if "recovery_sources" in item:
            references = [(source["contract_path"], source["contract_sha256"], source["state_path"],
                           source["state_sha256"], source["history_sha256"], None)
                          for source in item["recovery_sources"]]
        else:
            references = [(item["source_contract_path"], item["source_contract_sha256"], item["source_state_path"],
                           item["source_state_sha256"], item.get("source_history_sha256"), item.get("source_slice_id"))]
        for raw, contract_hash, state_path, state_hash, history_hash, slice_id in references:
            add(raw, repo, item["work_item"], contract_hash, state_path, state_hash, history_hash, slice_id)
    for repo in ([] if direct_only else draft["repos"]):
        lineage = GateFixLineage(draft, repo, lineage_cache, allow_invalid_telemetry=diagnostics is not None)
        budget_continuity(draft, repo, new_path, gate_lineage=lineage)
        if budget_results is not None:
            budget_results.setdefault(repo, {})["gate_fix_budget"] = lineage.summary(0)
        for (source, cached_repo, inherited_policy), (audited, _, _, _) in lineage.cache.items():
            if cached_repo == repo:
                if budget_results is not None:
                    budget_results[repo].setdefault("repo_histories", []).append({
                        "contract_path": str(source), "state_path": audited["state_path"],
                        "review_fix_count": audited["review_fix_count"],
                        "review_fix_limit": audited["review_fix_limit"]})
                source_policy = {"_read_policy": inherited_policy}
                add(source, repo, draft["budget_work_items"][repo], guarded_sha(source, source_policy),
                    audited["state_path"], audited["state_sha256"], audited["history_sha256"], None, source_policy)
        for item in draft.get("budget_continuity", []):
            if item.get("repo") != repo or item.get("slice_id") is None:
                continue
            current = item
            inherited = read_policy(policy_value)
            while current:
                source = absolute_file(current["source_contract_path"], {"_read_policy": inherited})
                source_value = with_read_policy(guarded_load(source, {"_read_policy": inherited}), inherited)
                inherited = read_policy(source_value)
                slice_id = current["source_slice_id"]
                audited = audit_slice_history(source, repo, slice_id, inherited_policy=inherited, strict=True)
                if budget_results is not None:
                    budget_results.setdefault(repo, {}).setdefault("slice_histories", []).append({
                        "contract_path": str(source), "slice_id": slice_id,
                        "state_path": audited["state_path"], "review_fix_count": audited["review_fix_count"],
                        "review_fix_limit": audited["review_fix_limit"],
                        "historical_used_passes": audited["historical_used_passes"]})
                add(source, repo, item["work_item"], guarded_sha(source, source_value), audited["state_path"],
                    audited["state_sha256"], audited["history_sha256"], slice_id, source_value)
                current = next((entry for entry in source_value.get("budget_continuity", [])
                                if entry.get("repo") == repo and entry.get("slice_id") == slice_id), None)
    return groups, replaced


def reserve_predecessors(draft, new_path, successor_hash, policy_value, *, lineage_cache=None, diagnostics=None, checked_inputs=None, budget_results=None, audit_only=False, direct_only=False, checked_dirs=None, access):
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    applied_findings = access.applied_findings
    bound = access.bound
    checked_slice_schedule = access.checked_slice_schedule
    collect_predecessor_scopes = access.collect_predecessor_scopes
    collect_predecessor_telemetry = access.collect_predecessor_telemetry
    event_manifest = access.event_manifest
    guarded_bytes = access.guarded_bytes
    guarded_exists = access.guarded_exists
    guarded_history = access.guarded_history
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    in_scope = access.in_scope
    json_bytes = access.json_bytes
    legacy_repair_evidence = access.legacy_repair_evidence
    manifest = access.manifest
    predecessor_phases = access.predecessor_phases
    read_policy = access.read_policy
    reconcile_legacy_repair = access.reconcile_legacy_repair
    replacement_chain = access.replacement_chain
    repo_read_excludes = access.repo_read_excludes
    require = access.require
    run_local_evidence_path = access.run_local_evidence_path
    slicer = access.slicer
    source_names = access.source_names
    state = access.state
    timestamp = access.timestamp
    validate_repo_finding_freshness = access.validate_repo_finding_freshness
    validate_repo_partial_retry = access.validate_repo_partial_retry
    with_read_policy = access.with_read_policy
    draft = with_read_policy(draft, read_policy(policy_value))
    require(not direct_only or audit_only, "Direct predecessor inspection is diagnostic only")
    if lineage_cache is None:
        lineage_cache = {}
    if checked_inputs is None:
        checked_inputs = {}
    groups, replaced = collect_predecessor_scopes(draft, new_path, policy_value, lineage_cache, diagnostics,
                                                  budget_results, direct_only)
    prepared = []
    approvals = {}
    def load_legacy_approvals(value, references):
        for reference in references:
            try:
                approvals.update(legacy_repair_evidence(value, [reference], checked_inputs))
            except (ValueError, OSError, KeyError, TypeError) as error:
                if diagnostics is None:
                    raise
                diagnostics.append({"check": "legacy_repair_recovery", "message": str(error)})

    load_legacy_approvals(draft, draft.get("legacy_repair_recovery", []))
    if not direct_only:
        for source, _, _, _ in groups:
            candidate = with_read_policy(guarded_load(source, draft), read_policy(draft))
            inherited = candidate.get("legacy_repair_recovery")
            if inherited:
                require(candidate.get("setup_replacement") is not None, "Legacy repair approval needs a published replacement")
                replacement_chain(candidate, source)
                load_legacy_approvals(candidate, inherited)
    used_approvals = set()
    for (source, repo, work_item, contract_hash), group in groups.items():
        scopes = group["scopes"]
        inherited = (*read_policy(policy_value), *group["policies"])
        old = with_read_policy(guarded_load(source, {"_read_policy": inherited}), inherited)
        if old.get("workflow") == "ship":
            slicer.validate_binding(state, source, old, read_policy(old), historical=True)
        if direct_only:
            require(guarded_sha(source, old) == contract_hash, "Predecessor contract seal mismatch")
            for scope in scopes:
                expected_dir = source.parent / repo
                if scope["slice_id"] is not None:
                    expected_dir = expected_dir / "slices" / state.relative_path(scope["slice_id"])
                state_path = absolute_file(scope["state_path"], old)
                require(guarded_resolve(state_path.parent, old) == guarded_resolve(expected_dir, old)
                        and guarded_sha(state_path, old) == scope["state_sha256"],
                        "Predecessor state seal mismatch")
        scope_states = {scope["slice_id"]: guarded_load(absolute_file(scope["state_path"], old), old) for scope in scopes}
        phases, phase_seals = collect_predecessor_telemetry(source, old, repo, checked_inputs, checked_dirs,
                                                            diagnostics)
        scope_histories = {}

        def histories(slice_id):
            if slice_id not in scope_histories:
                scope_directory = source.parent / repo
                if slice_id is not None:
                    scope_directory = scope_directory / "slices" / state.relative_path(slice_id)
                scope_histories[slice_id] = guarded_history(scope_directory, old)
            return scope_histories[slice_id]

        matched_repairs = set()
        recovered_repairs = set()
        recovered_phases = set()
        recovery_seals = {}
        for path, (digest, recovery, signers) in approvals.items():
            try:
                if recovery.get("repo") != repo or guarded_resolve(recovery.get("contract_path"), old) != source:
                    continue
                used_approvals.add(path)
                recovered, charged = reconcile_legacy_repair(
                    recovery, old, repo, source, contract_hash, scopes, phases, phase_seals, histories, signers,
                    checked_inputs)
                require(not recovered & recovered_phases and charged not in recovered_repairs,
                        "Legacy repairs reuse a phase or charged lifecycle event")
                recovered_phases.update(recovered)
                if charged is not None:
                    recovered_repairs.add(charged)
                recovery_seals[path] = digest
            except (ValueError, OSError, KeyError, TypeError, StopIteration) as error:
                if diagnostics is None:
                    raise
                diagnostics.append({"check": "legacy_repair_recovery", "path": path, "message": str(error)})

        phase_context = predecessor_phases.PredecessorPhaseContext(
            contract_hash=contract_hash,
            histories=histories,
            matched_repairs=matched_repairs,
            old=old,
            phase_seals=phase_seals,
            phases=phases,
            recovered_phases=recovered_phases,
            repo=repo,
            scope_states=scope_states,
            source=source)
        phase_access = predecessor_phases.PredecessorPhaseAccess(
            absolute_file=absolute_file,
            applied_findings=applied_findings,
            bound=bound,
            checked_slice_schedule=checked_slice_schedule,
            event_manifest=event_manifest,
            guarded_load=guarded_load,
            guarded_resolve=guarded_resolve,
            guarded_sha=guarded_sha,
            in_scope=in_scope,
            manifest=manifest,
            repo_read_excludes=repo_read_excludes,
            require=require,
            run_local_evidence_path=run_local_evidence_path,
            source_names=source_names,
            timestamp=timestamp,
            validate_repo_finding_freshness=validate_repo_finding_freshness,
            validate_repo_partial_retry=validate_repo_partial_retry,
            state=state, version=VERSION)
        phase_audit = predecessor_phases.PredecessorPhaseAudit(phase_context, phase_access)

        for phase_id, phase in phases.items():
            if diagnostics is None:
                phase_audit.audit(phase_id, phase)
                continue
            try:
                phase_audit.audit(phase_id, phase)
            except (ValueError, OSError, KeyError, TypeError) as error:
                issue = {"phase_id": phase_id, "message": str(error)}
                start = phase.get("phase-start", (None, {}))[1]
                end = phase.get("phase-end", (None, {}))[1]
                missing = []
                if start.get("phase") in {"review-fix", "gate-fix"}:
                    for label, boundary in (("start", start), ("end", end)):
                        if boundary and boundary.get("repair_source") is None:
                            missing.append(label + ".repair_source")
                    if (start.get("capsule_path") and end
                            and start.get("agent_id") == end.get("agent_id")):
                        missing.append("actual_repair_author")
                if missing:
                    if len(missing) >= 2 and end and end.get("status") != "passed":
                        missing.extend(("sealed_host_dispatch_and_result", "observed_file_versions_and_writes"))
                        if not end.get("checkpoint_sha256"):
                            missing.append("host_observation_seal")
                    issue["missing_bindings"] = missing
                diagnostics.append(issue)

        require(diagnostics is not None or recovered_repairs <= matched_repairs,
                "Legacy repair evidence lacks a validated charged lifecycle event")

        if (not histories(None)
                and draft.get("original_review_base", {}).get("repo") != repo):
            for scope in scopes:
                if scope["slice_id"] is None:
                    continue
                events = histories(scope["slice_id"])
                if not events:
                    continue
                initial = manifest(old, repo, events[0][2]["base_manifest"])
                latest = event_manifest(old, repo, events[-1][2])
                names = source_names(old, repo)
                changed = names.changed(initial, latest) & names.keys(events[-1][2].get("touched", []))
                if changed:
                    message = (f"Slice-only predecessor {old['run_id']}/{scope['slice_id']} "
                               "has changes requiring original_review_base")
                    if diagnostics is None:
                        raise ValueError(message)
                    diagnostics.append({"check": "slice_review_base", "slice_id": scope["slice_id"],
                                        "message": message})

        if audit_only:
            continue
        reservation = {"schema_version": VERSION, "source_contract_path": str(source),
                       "source_contract_sha256": contract_hash, "repo": repo, "work_item": work_item,
                       "successor_contract_path": str(guarded_resolve(new_path, policy_value)), "successor_contract_sha256": successor_hash,
                       "scopes": sorted(scopes, key=lambda scope: scope["slice_id"] or ""), "telemetry": phase_seals}
        if recovery_seals:
            reservation["legacy_repair_recovery"] = recovery_seals
        target = state.guard_excluded_paths((source.parent / repo / "successor-reservation.json").absolute(),
                                            read_policy(old), pinned=bool(read_policy(old)))
        payload = json_bytes(reservation)
        if checked_inputs is not None:
            checked_inputs[str(target)] = (guarded_sha(target, old) if guarded_exists(target, old) else None)
        if guarded_exists(target, old):
            existing = guarded_load(target, old)
            if guarded_bytes(target, old) != payload:
                earlier = absolute_file(existing.get("successor_contract_path"), old)
                earlier_identity = guarded_resolve(earlier, old)
                require(earlier_identity in replaced or
                        any(path == earlier_identity and source_repo == repo
                            and source_work == work_item and digest == existing.get("successor_contract_sha256")
                            for path, source_repo, source_work, digest in groups),
                        "Predecessor already reserved for a different successor")
                require(existing.get("schema_version") == VERSION
                        and guarded_resolve(existing.get("source_contract_path"), old) == source
                        and guarded_sha(earlier, old) == existing.get("successor_contract_sha256")
                        and existing.get("source_contract_sha256") == contract_hash and existing.get("repo") == repo
                        and existing.get("work_item") == work_item
                        and existing.get("telemetry") == reservation["telemetry"]
                        and existing.get("legacy_repair_recovery", {}) == recovery_seals
                        and isinstance(existing.get("scopes"), list)
                        and all(scope in reservation["scopes"] for scope in existing["scopes"]),
                        "Historical predecessor reservation mismatch")
        else:
            with state.open_directory(guarded_resolve(target.parent, old)):
                pass
            prepared.append((target, payload, old))
    for path in approvals.keys() - used_approvals:
        message = f"Legacy repair evidence does not bind an audited predecessor: {path}"
        if diagnostics is None:
            raise ValueError(message)
        diagnostics.append({"check": "legacy_repair_recovery", "message": message})
    return prepared
