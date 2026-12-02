"""Build and validate review packets against recorded source history."""

from pathlib import Path
from typing import Any, NamedTuple


class SliceOnlyReviewBaseAccess(NamedTuple):
    VERSION: Any
    absolute_file: Any
    audit_slice_history: Any
    budget_continuity: Any
    declared_read_policy: Any
    event_manifest: Any
    guard_path: Any
    guarded_history: Any
    guarded_load: Any
    guarded_resolve: Any
    guarded_sha: Any
    in_scope: Any
    manifest: Any
    read_policy: Any
    require: Any
    source_names: Any
    state: Any
    timestamp: Any
    with_read_policy: Any


class SuccessorReviewBaseAccess(NamedTuple):
    absolute_file: Any
    event_manifest: Any
    guard_path: Any
    guarded_load: Any
    guarded_resolve: Any
    history: Any
    manifest: Any
    predecessor_review_audit: Any
    read_policy: Any
    require: Any
    slice_only_review_base: Any
    source_names: Any
    state: Any
    with_read_policy: Any


class PacketAccess(NamedTuple):
    VERSION: Any
    absolute_file: Any
    contract: Any
    criteria_for: Any
    guard_path: Any
    guarded_load: Any
    history: Any
    manifest: Any
    pending_slice_recovery: Any
    read_policy: Any
    repo_read_excludes: Any
    require: Any
    require_unreserved: Any
    scope_input: Any
    seal_files: Any
    source_names: Any
    state: Any
    successor_review_base: Any


class SuccessorReviewPacketAccess(NamedTuple):
    absolute_file: Any
    bound: Any
    check_seals: Any
    guarded_load: Any
    guarded_sha: Any
    manifest: Any
    repo_read_excludes: Any
    require: Any
    run_local_evidence_path: Any
    state: Any




def slice_only_review_base(value, repo, contract_path, scope, baseline_dir, *, startup=None, slice_id=None, access):
    """Bind a review base to audited slices that predate repository lifecycle state."""
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    audit_slice_history = access.audit_slice_history
    budget_continuity = access.budget_continuity
    declared_read_policy = access.declared_read_policy
    event_manifest = access.event_manifest
    guard_path = access.guard_path
    guarded_history = access.guarded_history
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    in_scope = access.in_scope
    manifest = access.manifest
    read_policy = access.read_policy
    require = access.require
    source_names = access.source_names
    state = access.state
    timestamp = access.timestamp
    with_read_policy = access.with_read_policy
    declaration = value["original_review_base"]
    entries = [item for item in value.get("budget_continuity", [])
               if item.get("repo") == repo and item.get("slice_id") is not None]
    require(entries, "Slice-only review base needs predecessor slices")
    if len(entries) > 1:
        require("inherited_read_policy" in value,
                "Slice-only review with multiple sources needs a complete inherited read policy")
    names = source_names(value, repo)
    combined_policy = read_policy(value)
    supplied = {(root, path) for root, paths in combined_policy for path in paths}
    first_events, direct_states, direct_heads, slice_bases, seals = [], {}, {}, {}, []
    for item in entries:
        effective = with_read_policy(value, combined_policy)
        budget_continuity(effective, repo, contract_path, item["slice_id"])
        current = item
        visited = set()
        direct = True
        inherited = combined_policy
        later_base = None
        while current:
            source_policy = {"_read_policy": inherited}
            source = absolute_file(current.get("source_contract_path"), source_policy)
            source_id = state.relative_path(current.get("source_slice_id"))
            key = (guarded_resolve(source, source_policy), source_id)
            require(key not in visited, "Slice-only review base history cycle")
            visited.add(key)
            predecessor = with_read_policy(guarded_load(source, source_policy), inherited)
            if "inherited_read_policy" in value:
                required = {(root, path) for root, paths in declared_read_policy(predecessor) for path in paths}
                require(required <= supplied, "Inherited read policy omits a predecessor exclusion")
            inherited = read_policy(predecessor)
            combined_policy = read_policy(with_read_policy(value, (*combined_policy, *inherited)))
            predecessor = with_read_policy(predecessor, combined_policy)
            inherited = read_policy(predecessor)
            names = source_names(with_read_policy(value, combined_policy), repo)
            require(not guarded_history(source.parent / repo, predecessor),
                    "Slice-only review base requires a predecessor without repo state")
            audit = audit_slice_history(source, repo, source_id, inherited_policy=inherited, strict=True)
            expected_history = current.get("source_history_sha256")
            require(audit["state_sha256"] == current.get("source_state_sha256")
                    and (audit["history_sha256"] == expected_history or (not direct and expected_history is None)),
                    f"Slice-only history changed: {source_id}")
            events = guarded_history(source.parent / repo / "slices" / source_id, predecessor)
            first, latest = events[0][2], events[-1][2]
            schedule_ref = predecessor.get("slice_schedules", {}).get(repo)
            require(isinstance(schedule_ref, dict), f"Slice-only predecessor lacks a schedule: {source_id}")
            schedule_path = absolute_file(schedule_ref.get("path"), predecessor)
            require(guarded_sha(schedule_path, predecessor) == schedule_ref.get("sha256"),
                    f"Slice-only predecessor schedule changed: {source_id}")
            schedule = guarded_load(schedule_path, predecessor)
            require(isinstance(schedule, dict) and schedule.get("schema_version") == VERSION
                    and schedule.get("approved") is True
                    and schedule.get("run_id") == predecessor.get("run_id") and schedule.get("repo") == repo,
                    f"Slice-only predecessor schedule is not approved: {source_id}")
            state.text(schedule.get("approved_by"), "slice-only predecessor schedule approver")
            timestamp(schedule.get("approved_at"))
            items = [entry for entry in schedule.get("slices", []) if entry.get("id") == source_id]
            require(len(items) == 1 and isinstance(items[0].get("write_scope"), list),
                    f"Slice-only predecessor has no unique scope: {source_id}")
            previous_touched = set()
            for _, _, event in events:
                event_paths = event.get("touched")
                require(isinstance(event_paths, list) and all(isinstance(path, str) for path in event_paths),
                        f"Slice-only predecessor has invalid touched paths: {source_id}")
                event_touched = names.keys(event_paths)
                require(event.get("schedule_sha256") == schedule_ref["sha256"]
                        and event.get("base_manifest") == first.get("base_manifest")
                        and previous_touched <= event_touched
                        and all(in_scope(path, items[0]["write_scope"], names) for path in event_paths),
                        f"Slice-only predecessor scope or base changed: {source_id}")
                previous_touched = event_touched
            first_events.append((timestamp(first["at"]), source, first, predecessor))
            current_manifest = event_manifest(predecessor, repo, latest)
            first_base = manifest(predecessor, repo, first["base_manifest"])
            require(current_manifest["head"] == first_base["head"],
                    f"Slice-only predecessor HEAD changed during work: {source_id}")
            for _, _, event in events:
                for field in ("base_manifest", "source_manifest"):
                    artifact = absolute_file(event.get(field), predecessor)
                    require(event.get("artifact_hashes", {}).get(str(artifact)) == guarded_sha(artifact, predecessor),
                            f"Slice-only {field} lacks a valid history seal: {source_id}")
                require(manifest(predecessor, repo, event["base_manifest"])["head"] == first_base["head"]
                        and event_manifest(predecessor, repo, event)["head"] == first_base["head"],
                        f"Slice-only predecessor HEAD changed during work: {source_id}")
            current_files = names.files(current_manifest["files"])
            touched = names.keys(latest.get("touched", []))
            require(touched <= current_files.keys(), f"Slice-only source lacks touched files: {source_id}")
            if later_base is not None:
                later_files = names.files(later_base["files"])
                require(later_base["head"] == current_manifest["head"],
                        f"Slice-only predecessor HEAD differs at handoff: {source_id}")
                require(all(path in later_files and later_files[path] == current_files[path] for path in touched),
                        f"Slice-only predecessor source differs at handoff: {source_id}")
            anchor = next((event for _, _, event in reversed(events)
                           if event.get("status") in {"implemented", "edited-unverified"}), None)
            require(anchor is not None, f"Slice-only history lacks an implementation anchor: {source_id}")
            anchor_files = names.files(event_manifest(predecessor, repo, anchor)["files"])
            require(all(current_files[path] == anchor_files.get(path, state.MISSING) for path in touched),
                    f"Slice-only predecessor has unrecorded changes: {source_id}")
            if direct:
                direct_states[item["slice_id"]] = {path: current_files[path] for path in touched}
                direct_heads[item["slice_id"]] = current_manifest["head"]
                direct = False
            else:
                require(touched <= direct_states[item["slice_id"]].keys(),
                        f"Slice-only successor omits predecessor paths: {source_id}")
            seals.extend((str(source), audit["state_path"], str(schedule_path), first["base_manifest"],
                          latest["source_manifest"]))
            prior = [entry for entry in predecessor.get("budget_continuity", [])
                     if entry.get("repo") == repo and entry.get("slice_id") == source_id]
            require(len(prior) <= 1, "Duplicate slice-only predecessor continuity")
            later_base = first_base
            if not prior:
                slice_bases[item["slice_id"]] = later_base
            current = prior[0] if prior else None
    value = with_read_policy(value, combined_policy)
    names = source_names(value, repo)
    direct_states = {identifier: names.files(files) for identifier, files in direct_states.items()}
    _, first_source, first, first_value = min(first_events, key=lambda entry: entry[0])
    first_value = with_read_policy(first_value, combined_policy)
    initial_path = absolute_file(first.get("base_manifest"), first_value)
    require(guarded_resolve(initial_path, first_value) == guarded_resolve(declaration.get("initial_manifest"), value),
            "Slice-only review base differs from earliest slice base")
    initial = manifest(first_value, repo, initial_path)
    initial_files = names.files(initial["files"])
    expected = {}
    owners = {}
    for identifier, paths in direct_states.items():
        require(slice_bases[identifier]["head"] == initial["head"],
                f"Slice-only bases use different HEAD revisions: {identifier}")
        require(direct_heads[identifier] == initial["head"],
                f"Slice-only predecessor HEAD changed: {identifier}")
        slice_files = names.files(slice_bases[identifier]["files"])
        for path, file_state in paths.items():
            require(path not in owners, f"Slice-only path has multiple owners: {path}")
            require(path in initial_files, f"Slice-only base lacks path: {path}")
            require(path in slice_files and slice_files[path] == initial_files[path],
                    f"Slice-only bases disagree for path: {path}")
            owners[path] = identifier
            expected[path] = file_state
    changed = {path for path, file_state in expected.items() if initial_files[path] != file_state}
    if scope is not None:
        scope_keys = names.keys(scope)
        required = changed if slice_id is None else {path for path in changed if owners[path] == slice_id}
        require(required <= scope_keys, "Review omits predecessor changes: " + ", ".join(sorted(required - scope_keys)))
        require(scope_keys <= initial_files.keys(), "Slice-only base lacks full review scope")
    else:
        scope_keys = changed
    baseline = guarded_resolve(baseline_dir, value)
    require(baseline == guarded_resolve(declaration.get("first_touch_baseline"), value)
            and baseline.is_relative_to(guarded_resolve(first_source.parent, first_value)),
            "Slice-only baseline must belong to the earliest predecessor")
    for path in sorted(scope_keys):
        record = state.baseline_record(Path(value["repo_paths"][repo]), baseline, path,
                                       guard=lambda name: guard_path(name, value))
        require(record is not None and record.get("state") == initial_files[path]
                and state.file_state(state.safe_path(baseline, record["path"],
                                                    guard=lambda name: guard_path(name, value))) == record["state"],
                f"Slice-only first-touch record differs: {path}")
    if startup is not None:
        require(startup["head"] == initial["head"], "Successor startup HEAD differs from slice history")
        actual = names.files(startup["files"])
        for path in scope_keys:
            require(actual.get(path, state.MISSING) == expected.get(path, initial_files[path]),
                    f"Successor startup differs from slice history: {path}")
    return seals, owners, changed


def successor_review_base(value, repo, contract_path, scope, baseline_dir, *, startup=None, lineage_cache=None, access):
    """Bind a successor's review to the predecessor's audited first-touch base."""
    absolute_file = access.absolute_file
    event_manifest = access.event_manifest
    guard_path = access.guard_path
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    history = access.history
    manifest = access.manifest
    predecessor_review_audit = access.predecessor_review_audit
    read_policy = access.read_policy
    require = access.require
    slice_only_review_base = access.slice_only_review_base
    source_names = access.source_names
    state = access.state
    with_read_policy = access.with_read_policy
    declaration = value.get("original_review_base")
    if declaration is None:
        return []
    require(isinstance(declaration, dict), "Invalid original review base")
    if declaration.get("repo") != repo:
        return []
    continuity = [item for item in value.get("budget_continuity", [])
                  if item.get("repo") == repo and item.get("slice_id") is None]
    if not continuity:
        seals, _, _ = slice_only_review_base(value, repo, contract_path, scope, baseline_dir, startup=startup)
        return seals
    require(len(continuity) == 1 and "recovery_sources" not in continuity[0],
            "Original review base needs one audited repository predecessor")
    item = continuity[0]
    source = absolute_file(item.get("source_contract_path"), value)
    audit = predecessor_review_audit(value, repo, source, lineage_cache)
    require(audit["state_sha256"] == item.get("source_state_sha256")
            and audit["history_sha256"] == item.get("source_history_sha256"),
            "Original review base predecessor history changed")
    predecessor = with_read_policy(guarded_load(source, value), read_policy(value))
    latest = guarded_load(audit["state_path"], predecessor)
    initial_path = absolute_file(latest.get("initial_manifest"), predecessor)
    declared_initial = absolute_file(declaration.get("initial_manifest"), value)
    require(guarded_resolve(declared_initial, value) == guarded_resolve(initial_path, predecessor),
            "Original review base initial manifest differs from predecessor")
    historical_baseline = guarded_resolve(latest.get("baseline_dir"), predecessor)
    require(guarded_resolve(declaration.get("first_touch_baseline"), value) == historical_baseline
            and guarded_resolve(baseline_dir, value) == historical_baseline,
            "Original review base baseline differs from predecessor")
    initial = manifest(predecessor, repo, initial_path)
    historical = event_manifest(predecessor, repo, latest)
    names = source_names(predecessor, repo)
    historical_scope = names.keys(latest.get("scope", []))
    historical_changes = names.changed(initial, historical)
    changed = historical_changes & historical_scope
    if startup is not None:
        require(scope is not None, "Successor startup requires a declared scope")
        scope_keys = names.keys(scope)
        unowned = (historical_changes - historical_scope) & scope_keys
        require(not unowned, "Successor scope claims unowned predecessor changes: " + ", ".join(sorted(unowned)))
        startup_files = names.files(startup["files"])
        historical_files = names.files(historical["files"])
        drift = {name for name in scope_keys
                 if startup_files.get(name, state.MISSING) != historical_files.get(name, state.MISSING)}
        require(not drift, "Successor startup differs from predecessor on scoped paths: " + ", ".join(sorted(drift)))
    events = history(source.parent / repo, predecessor)
    anchor = next((event for _, _, event in reversed(events)
                   if event.get("status") in {"implemented", "edited-unverified"}), None)
    require(anchor is not None or not changed, "Predecessor changes lack a recorded implementation")
    if anchor is not None:
        anchor_files = names.files(event_manifest(predecessor, repo, anchor)["files"])
        historical_files = names.files(historical["files"])
        for name in historical_scope:
            require(anchor_files.get(name, state.MISSING) == historical_files.get(name, state.MISSING),
                    f"Predecessor path has unrecorded changes after the last repair: {name}")
    if scope is not None:
        missing = changed - names.keys(scope)
        require(not missing, "Review omits predecessor changes: " + ", ".join(sorted(missing)))
    initial_files = names.files(initial["files"])
    for name in sorted(names.keys(scope) if scope is not None else changed):
        record = state.baseline_record(Path(predecessor["repo_paths"][repo]), historical_baseline, name,
                                       guard=lambda path: guard_path(path, predecessor))
        require(record is not None and record.get("state") == initial_files.get(name, state.MISSING)
                and state.file_state(state.safe_path(historical_baseline, record["path"],
                                                    guard=lambda path: guard_path(path, predecessor))) == record["state"],
                f"Original review base first-touch record differs: {name}")
    return [str(source), audit["state_path"], str(initial_path), latest["source_manifest"]]


def packet(contract_path, repo, scope_path, baseline_dir, out, *, access):
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    contract = access.contract
    criteria_for = access.criteria_for
    guard_path = access.guard_path
    guarded_load = access.guarded_load
    history = access.history
    manifest = access.manifest
    pending_slice_recovery = access.pending_slice_recovery
    read_policy = access.read_policy
    repo_read_excludes = access.repo_read_excludes
    require = access.require
    require_unreserved = access.require_unreserved
    scope_input = access.scope_input
    seal_files = access.seal_files
    source_names = access.source_names
    state = access.state
    successor_review_base = access.successor_review_base
    value = contract(contract_path)
    require_unreserved(value, contract_path, repo)
    require(repo in value["repos"], "Unknown packet repo")
    scope = scope_input(Path(scope_path).absolute(), value)
    successor_review_base(value, repo, contract_path, scope, baseline_dir)
    directory = Path(out)
    require(directory.is_absolute() and guard_path(directory, value).resolve().is_relative_to(Path(contract_path).parent.resolve()),
            "Review packet must remain in run directory")
    require(not directory.exists(), "Review packet directory already exists")
    events = history(Path(contract_path).parent / repo, value)
    previous_state = events[-1][2] if events else {}
    source_scope = sorted(set(scope) | set(previous_state.get("source_scope", [])))
    excludes = previous_state.get("excludes", [])
    read_excludes = repo_read_excludes(value, repo)
    current = state.capture(value["repo_paths"][repo], source_scope, excludes, read_excludes,
                            policies=read_policy(value))
    changes = state.delta(value["repo_paths"][repo], baseline_dir, scope)
    state.match(current, state.capture(value["repo_paths"][repo], source_scope, excludes, read_excludes,
                                       policies=read_policy(value)))
    reviews = [e[2] for e in events if e[2]["status"] in {"needs-fix", "reviewed"}
               and not e[2].get("budget_grant_applied") and not e[2].get("deferral_applied")
               and not e[2].get("fix_requirement_amendment_applied")]
    previous = manifest(value, repo, reviews[-1]["source_manifest"]) if reviews else None
    changed = sorted(source_names(value, repo).changed(previous, current)
                     if previous else current["files"])
    open_findings = (guarded_load(absolute_file(reviews[-1]["review_path"], value), value)["findings"]
                     if reviews else [])
    state.write_once(directory / "source.json", current)
    state.write_once(directory / "delta.json", changes)
    index = {
        "schema_version": VERSION, "run_id": value["run_id"], "repo": repo,
        "source_manifest": str(directory / "source.json"), "delta_path": str(directory / "delta.json"),
        "scope": scope, "changed_since_review": changed, "criteria": criteria_for(value, repo),
        "required_passes": value["required_passes"][repo],
        "prior_reviews": [r["review_path"] for r in reviews],
        "open_findings": open_findings,
    }
    recovery = pending_slice_recovery(events)
    if recovery:
        index["slice_repair_recovery_path"] = recovery["slice_repair_recovery_path"]
        index["applied_path"] = recovery["applied_path"]
    if value.get("original_review_base", {}).get("repo") == repo:
        index["artifact_hashes"] = seal_files([contract_path, index["source_manifest"], index["delta_path"]], value)
    state.write_once(directory / "index.json", index)


def successor_review_packet(value, repo, contract_path, scope, baseline_dir, final, review_result, *, access):
    absolute_file = access.absolute_file
    bound = access.bound
    check_seals = access.check_seals
    guarded_load = access.guarded_load
    guarded_sha = access.guarded_sha
    manifest = access.manifest
    repo_read_excludes = access.repo_read_excludes
    require = access.require
    run_local_evidence_path = access.run_local_evidence_path
    state = access.state
    path = run_local_evidence_path(review_result.get("packet_path"), Path(contract_path).parent, value,
                                   "Successor review packet")
    require(guarded_sha(path, value) == review_result.get("packet_sha256"), "Successor review packet hash mismatch")
    index = guarded_load(path, value)
    bound(value, repo, index)
    require(index.get("scope") == scope, "Successor review packet scope differs from review")
    source_path = absolute_file(index.get("source_manifest"), value)
    delta_path = absolute_file(index.get("delta_path"), value)
    require(source_path.parent == path.parent and delta_path.parent == path.parent,
            "Successor review packet files must share its directory")
    expected = {str(contract_path), str(source_path), str(delta_path)}
    seals = index.get("artifact_hashes")
    require(isinstance(seals, dict) and expected <= seals.keys(), "Successor review packet lacks file seals")
    check_seals(seals, value)
    state.match_source(manifest(value, repo, source_path), final, repo_read_excludes(value, repo))
    require(guarded_load(delta_path, value) == state.delta(value["repo_paths"][repo], baseline_dir, scope),
            "Successor review packet delta differs from first-touch source")
    return [str(path), str(source_path), str(delta_path)]
