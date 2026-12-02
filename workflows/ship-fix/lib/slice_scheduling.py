"""Validate slice schedules and coordinate parallel batches."""

from datetime import datetime, timezone
import fnmatch
import json
from pathlib import Path
import hashlib
import json
import re
from typing import Any, NamedTuple


class SliceSchedulingAccess(NamedTuple):
    GateFixLineage: Any
    SLICE_FIELDS: Any
    VERSION: Any
    absolute_file: Any
    accepted_slices: Any
    batches: Any
    bound: Any
    carried_repo_scope: Any
    check_seals: Any
    checked_slice_schedule: Any
    contract: Any
    deliverable_selection: Any
    delivery_scope: Any
    event_manifest: Any
    fresh: Any
    guard_path: Any
    guarded_bytes: Any
    guarded_load: Any
    guarded_names: Any
    guarded_resolve: Any
    guarded_sha: Any
    in_scope: Any
    manifest: Any
    predecessor_review_audit: Any
    read_policy: Any
    repo_read_excludes: Any
    require: Any
    require_carried_repo_owners: Any
    require_unreserved: Any
    scope_prefix: Any
    scopes_overlap: Any
    seal_files: Any
    slice_only_review_base: Any
    slicer: Any
    source_names: Any
    state: Any
    timestamp: Any
    unique_ids: Any
    validate_history: Any
    with_read_policy: Any


def batches(contract_path, repo, value=None, *, access):
    require = access.require
    directory = Path(contract_path).parent / repo / "batches"
    found = {}
    if value is not None:
        pinned_directory = access.guarded_resolve(Path(contract_path).parent.absolute(), value) / repo / "batches"
        paths = (directory / name for name in access.guarded_names(pinned_directory, value, pinned=True)
                 if fnmatch.fnmatchcase(name, "batch-*-*.json"))
    else:
        paths = directory.glob("batch-*-*.json") if directory.is_dir() else []
    for path in paths:
        match = re.fullmatch(r"batch-(\d+)-(start|barrier)\.json", path.name)
        require(match, f"Unexpected batch artifact: {path.name}")
        found.setdefault(int(match[1]), {})[match[2]] = path
    require(sorted(found) == list(range(1, len(found) + 1)), "Broken batch sequence")
    return directory, found


def batch_start(contract_path, repo, schedule_path, members, base_path, baseline_dir, scope, out, *, access):
    """Open one shared-checkout write window for a computed group; the orchestrator alone calls this."""
    VERSION = access.VERSION
    accepted_slices = access.accepted_slices
    batches = access.batches
    checked_slice_schedule = access.checked_slice_schedule
    contract = access.contract
    fresh = access.fresh
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    read_policy = access.read_policy
    require = access.require
    require_unreserved = access.require_unreserved
    seal_files = access.seal_files
    slicer = access.slicer
    state = access.state
    value = contract(contract_path)
    slicer.require_setup(state, Path(contract_path), value, read_policy(value))
    require_unreserved(value, contract_path, repo)
    schedule, plan = checked_slice_schedule(value, repo, schedule_path)
    require(sorted(members) == sorted(next((g for g in plan["groups"] if set(members) <= set(g)), [])),
            "Members must be exactly one computed schedule group")
    by_id = {i["id"]: i for i in schedule["slices"]}
    root = Path(contract_path).parent / repo
    for identifier in members:
        require(not guarded_resolve(root / "slices" / identifier, value).is_dir(),
                f"Slice already started: {identifier}")
        require(set(by_id[identifier]["depends_on"]) <= accepted_slices(contract_path, repo, set(by_id[identifier]["depends_on"])),
                f"Predecessors of {identifier} are not accepted")
    directory, found = batches(contract_path, repo, value)
    if found:
        last = found[max(found)]
        require("barrier" in last, "A batch is still open; close it at its barrier first")
        require(guarded_load(last["barrier"], value).get("status") != "violation",
                "The previous batch ended in a violation; a human must resolve it")
    number = len(found) + 1
    output = guarded_resolve(Path(contract_path).parent.absolute(), value) / repo / "batches" / f"batch-{number}-start.json"
    require(guarded_resolve(Path(out).absolute(), value) == output,
            "Invalid batch start path")
    baseline_dir = str(baseline_dir)
    require(Path(baseline_dir).is_absolute() and guarded_resolve(baseline_dir, value).is_dir(),
            "Batch needs an absolute baseline directory")
    base = fresh(value, repo, base_path, scope)
    state.write_once(output, {"schema_version": VERSION, "run_id": value["run_id"], "repo": repo, "batch": number,
                           "members": sorted(members), "write_scopes": {i: by_id[i]["write_scope"] for i in members},
                           "base_manifest": str(base_path), "base_fingerprint": base["fingerprint"],
                           "baseline_dir": baseline_dir, "scope": list(scope), "schedule_sha256": plan["schedule_sha256"],
                           "at": datetime.now(timezone.utc).isoformat(), "status": "open",
                           "artifact_hashes": seal_files([contract_path, schedule_path, base_path], value)}, pinned=True)


def batch_barrier(contract_path, repo, schedule_path, start_path, manifest_path, results_path, out, *, access):
    """Close a write window: all writers stopped, every change attributed to exactly one member, nothing else moved."""
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    batches = access.batches
    bound = access.bound
    check_seals = access.check_seals
    checked_slice_schedule = access.checked_slice_schedule
    contract = access.contract
    fresh = access.fresh
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    in_scope = access.in_scope
    manifest = access.manifest
    require = access.require
    require_unreserved = access.require_unreserved
    seal_files = access.seal_files
    source_names = access.source_names
    state = access.state
    value = contract(contract_path)
    require_unreserved(value, contract_path, repo)
    _, plan = checked_slice_schedule(value, repo, schedule_path)
    start_file = absolute_file(start_path, value)
    pinned_directory = guarded_resolve(Path(contract_path).parent.absolute(), value) / repo / "batches"
    require(guarded_resolve(start_file, value).parent == pinned_directory,
            "Batch start must be inside the run's batch directory")
    with state.capture_open(pinned_directory / start_file.name) as handle:
        start = json.load(handle)
    bound(value, repo, start)
    check_seals(start["artifact_hashes"], value)
    directory, found = batches(contract_path, repo, value)
    number = start["batch"]
    require(found.get(number, {}).get("start") == Path(start_path) and "barrier" not in found[number]
            and number == max(found), "Barrier must close the latest open batch")
    output = guarded_resolve(Path(contract_path).parent.absolute(), value) / repo / "batches" / f"batch-{number}-barrier.json"
    require(guarded_resolve(Path(out).absolute(), value) == output,
            "Invalid batch barrier path")
    require(start["schedule_sha256"] == plan["schedule_sha256"], "Schedule changed during batch")
    results = guarded_load(absolute_file(results_path, value), value)
    require(isinstance(results, list) and sorted(r.get("slice_id") for r in results) == start["members"],
            "A result is required for exactly every batch member")
    for result in results:
        state.text(result.get("agent_id"), "batch writer agent ID")
        require(result.get("status") in {"passed", "failed", "blocked", "interrupted"}, "Invalid writer status")
    base = manifest(value, repo, start["base_manifest"])
    final = fresh(value, repo, manifest_path, start["scope"])
    names = source_names(value, repo)
    spellings = names.spellings(base["files"].keys() | final["files"].keys())
    reported = {names.key(path): path for path in sorted(base["files"])}
    reported.update({names.key(path): path for path in sorted(final["files"])})
    changed = sorted(names.changed(base, final))
    owned, violations = {i: [] for i in start["members"]}, []
    if base.get("head") != final.get("head"):
        violations.append("git HEAD moved during the batch")
    for path in changed:
        owners = [i for i in start["members"]
                  if any(in_scope(name, start["write_scopes"][i], names) for name in spellings[path])]
        if len(owners) == 1:
            owned[owners[0]].append(reported[path])
        else:
            violations.append(f"{path}: " + ("no member owns it" if not owners else "several members own it"))
    if not violations and changed:
        try:
            delta = state.delta(value["repo_paths"][repo], start["baseline_dir"], [reported[p] for p in changed])
        except ValueError as error:
            violations.append(str(error))
        else:
            base_files = names.files(base["files"])
            for entry in delta["changes"]:
                if entry["before"] != base_files.get(names.key(entry["path"]), state.MISSING):
                    violations.append(f"{entry['path']}: baseline differs from the batch start state")
    record = {"schema_version": VERSION, "run_id": value["run_id"], "repo": repo, "batch": number,
              "members": start["members"], "base_manifest": start["base_manifest"], "final_manifest": str(manifest_path),
              "owned": owned, "results": {r["slice_id"]: r["status"] for r in results},
              "writers": {r["slice_id"]: r["agent_id"] for r in results}, "violations": violations,
              "status": "violation" if violations else ("closed" if all(r["status"] == "passed" for r in results)
                                                          else "closed-incomplete"),
              "at": datetime.now(timezone.utc).isoformat(),
              "artifact_hashes": seal_files([contract_path, start_path, manifest_path, results_path], value)}
    state.write_once(output, record, pinned=True)
    require(not violations, "Batch violation: " + "; ".join(violations))


def predecessor_review_audit(value, repo, source, lineage_cache, *, access):
    GateFixLineage = access.GateFixLineage
    read_policy = access.read_policy
    validate_history = access.validate_history
    if lineage_cache is None:
        return validate_history(source, repo, inherited_policy=read_policy(value))
    return GateFixLineage(value, repo, lineage_cache).audit(source, set())


def require_carried_repo_owners(schedule, changed, historical_scope, carried, names, *, access):
    in_scope = access.in_scope
    require = access.require
    missing, ambiguous = [], []
    repo_owned = names.keys(carried)
    for path in sorted(changed & names.keys(historical_scope)):
        owners = sum(in_scope(path, item["write_scope"], names) for item in schedule["slices"])
        owners += path in repo_owned
        if not owners:
            missing.append(path)
        elif owners > 1:
            ambiguous.append(path)
    require(not missing and not ambiguous, "; ".join(
        (["Historical approved paths lack a successor owner: " + ", ".join(missing)] if missing else [])
        + (["Historical approved paths have multiple successor owners: " + ", ".join(ambiguous)] if ambiguous else [])))


def carried_repo_scope(value, repo, schedule, *, lineage_cache=None, access):
    """Verify repo-owned paths carried from an approved predecessor amendment."""
    absolute_file = access.absolute_file
    event_manifest = access.event_manifest
    guard_path = access.guard_path
    guarded_load = access.guarded_load
    guarded_sha = access.guarded_sha
    in_scope = access.in_scope
    manifest = access.manifest
    predecessor_review_audit = access.predecessor_review_audit
    read_policy = access.read_policy
    require = access.require
    require_carried_repo_owners = access.require_carried_repo_owners
    source_names = access.source_names
    state = access.state
    with_read_policy = access.with_read_policy
    if (value.get("original_review_base", {}).get("repo") != repo
            and (value.get("_pending_replacement") or value.get("setup_replacement"))):
        item = next((entry for entry in value.get("budget_continuity", [])
                     if entry.get("repo") == repo and entry.get("slice_id") is None), None)
        if item and "recovery_sources" in item:
            raise ValueError("Replacement with multiple predecessor histories needs an established review base")
        if item:
            source = absolute_file(item.get("source_contract_path"), value)
            audit = predecessor_review_audit(value, repo, source, lineage_cache)
            require(audit["state_sha256"] == item.get("source_state_sha256")
                    and audit["history_sha256"] == item.get("source_history_sha256"),
                    "Predecessor history changed while checking carried scope")
            predecessor = with_read_policy(guarded_load(source, value), read_policy(value))
            latest = guarded_load(audit["state_path"], predecessor)
            initial = manifest(predecessor, repo, latest["initial_manifest"])
            historical = event_manifest(predecessor, repo, latest)
            names = source_names(predecessor, repo)
            changes = names.changed(initial, historical) & names.keys(latest.get("scope", []))
            require(not changes, "Replacement with predecessor changes requires original_review_base")
    declaration = schedule.get("carried_repo_scope")
    if declaration is None:
        if value.get("original_review_base", {}).get("repo") == repo:
            item = next((entry for entry in value.get("budget_continuity", [])
                         if entry.get("repo") == repo and entry.get("slice_id") is None), None)
            if item and "recovery_sources" not in item:
                source = absolute_file(item.get("source_contract_path"), value)
                predecessor = with_read_policy(guarded_load(source, value), read_policy(value))
                latest_path = absolute_file(item.get("source_state_path"), predecessor)
                require(guarded_sha(latest_path, predecessor) == item.get("source_state_sha256"),
                        "Carried repository scope predecessor state changed")
                latest = guarded_load(latest_path, predecessor)
                audit = predecessor_review_audit(value, repo, source, lineage_cache)
                require(audit["state_sha256"] == item.get("source_state_sha256")
                        and audit["history_sha256"] == item.get("source_history_sha256"),
                        "Carried repository scope predecessor history changed")
                names = source_names(value, repo)
                initial = manifest(predecessor, repo, latest["initial_manifest"])
                historical = event_manifest(predecessor, repo, latest)
                require_carried_repo_owners(schedule, names.changed(initial, historical),
                                            latest.get("scope", []), [], names)
        return [], []
    require(isinstance(declaration, dict) and declaration.get("owner") == "repo",
            "Carried repository scope needs a repo owner")
    require(value.get("original_review_base", {}).get("repo") == repo,
            "Carried repository scope needs the predecessor review base")
    paths = declaration.get("paths")
    require(isinstance(paths, list) and paths and all(isinstance(path, str) for path in paths),
            "Carried repository scope needs paths")
    names = source_names(value, repo)
    require(len(names.keys(paths)) == len(paths), "Carried repository scope paths must be unique")
    for path in paths:
        state.relative_path(path)
        require(not any(char in path for char in "*?[]"), "Carried repository scope needs exact paths")
        guard_path(Path(value["repo_paths"][repo]) / path, value, scope=True)
        require(not any(in_scope(path, item["write_scope"], names) for item in schedule["slices"]),
                "Carried repository path belongs to a slice")
    continuity = [item for item in value.get("budget_continuity", [])
                  if item.get("repo") == repo and item.get("slice_id") is None]
    require(len(continuity) == 1 and "recovery_sources" not in continuity[0],
            "Carried repository scope needs one predecessor")
    item = continuity[0]
    source = absolute_file(item.get("source_contract_path"), value)
    audit = predecessor_review_audit(value, repo, source, lineage_cache)
    require(audit["state_sha256"] == item.get("source_state_sha256")
            and audit["history_sha256"] == item.get("source_history_sha256"),
            "Carried repository scope predecessor history changed")
    predecessor = with_read_policy(guarded_load(source, value), read_policy(value))
    latest = guarded_load(audit["state_path"], predecessor)
    amendment_path = absolute_file(declaration.get("source_amendment_path"), predecessor)
    require(str(amendment_path) == latest.get("scope_amendment_path")
            and guarded_sha(amendment_path, predecessor) == declaration.get("source_amendment_sha256"),
            "Carried repository scope amendment binding differs")
    amendment = guarded_load(amendment_path, predecessor)
    require(names.keys(paths) <= names.keys(amendment.get("paths", [])),
            "Carried repository scope includes paths without predecessor approval")
    initial = manifest(predecessor, repo, latest["initial_manifest"])
    historical = event_manifest(predecessor, repo, latest)
    changes = names.changed(initial, historical)
    require(names.keys(paths) <= changes,
            "Carried repository scope includes paths without predecessor changes")
    required = {names.key(path) for path in amendment.get("paths", [])
                if names.key(path) in changes and not any(
                    in_scope(path, entry["write_scope"], names) for entry in schedule["slices"])}
    require(names.keys(paths) == required, "Carried repository scope must cover all unassigned approved paths")
    require_carried_repo_owners(schedule, changes, latest.get("scope", []), paths, names)
    return paths, [str(source), audit["state_path"], str(amendment_path), latest["source_manifest"]]


def slice_schedule(contract_path, repo, schedule_path, *, access):
    """Validate a human-approved slice schedule and return execution groups.

    Groups are computed from depends_on, never trusted from the proposal. A group may hold several slices
    only when every member allows parallelism, scopes and resources are disjoint and the approved
    max_parallel allows it; otherwise members run sequentially in separate groups.
    """
    checked_slice_schedule = access.checked_slice_schedule
    contract = access.contract
    _, plan = checked_slice_schedule(contract(contract_path), repo, schedule_path)
    return plan


def selected_slice(value, repo, slice_id=None, schedule_path=None, *, access):
    checked_slice_schedule = access.checked_slice_schedule
    require = access.require
    if slice_id is None:
        require(schedule_path is None, "--schedule needs --slice")
        return None
    require(schedule_path, "--slice needs --schedule")
    schedule, _ = checked_slice_schedule(value, repo, schedule_path)
    item = next((entry for entry in schedule["slices"] if entry["id"] == slice_id), None)
    require(item is not None, "Unknown slice")
    return item


def checked_slice_schedule(value, repo, schedule_path, *, lineage_cache=None, access):
    """Validate the sealed schedule in the caller's contract and read policy."""
    SLICE_FIELDS = access.SLICE_FIELDS
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    carried_repo_scope = access.carried_repo_scope
    deliverable_selection = access.deliverable_selection
    delivery_scope = access.delivery_scope
    guard_path = access.guard_path
    guarded_bytes = access.guarded_bytes
    in_scope = access.in_scope
    repo_read_excludes = access.repo_read_excludes
    require = access.require
    scope_prefix = access.scope_prefix
    scopes_overlap = access.scopes_overlap
    slice_only_review_base = access.slice_only_review_base
    source_names = access.source_names
    state = access.state
    timestamp = access.timestamp
    unique_ids = access.unique_ids
    require(repo in value["repos"], "Unknown slice repo")
    path = absolute_file(schedule_path, value)
    content = guarded_bytes(path, value)
    schedule_hash = hashlib.sha256(content).hexdigest()
    schedule = json.loads(content)
    require(isinstance(schedule, dict) and schedule.get("schema_version") == VERSION
            and schedule.get("run_id") == value["run_id"] and schedule.get("repo") == repo,
            "Slice schedule is not bound to this run/repo")
    state.text(schedule.get("approved_by"), "slice schedule approver")
    require(schedule.get("approved") is True, "Slice schedule is not explicitly approved")
    timestamp(schedule.get("approved_at"))
    declared = value.get("slice_schedules", {}).get(repo)
    require(isinstance(declared, dict) and declared.get("path") == str(path) and declared.get("sha256") == schedule_hash,
            "Approved slice schedule must be declared in the contract with its hash")
    concurrency = schedule.get("max_parallel", 1)
    require(type(concurrency) is int and 1 <= concurrency <= 3, "max_parallel must be an integer from 1 to 3")
    items = schedule.get("slices")
    ids = unique_ids(items, "slices")
    require(ids, "Slice schedule cannot be empty")
    added_ids = {criterion["id"] for addition in value.get("_fix_amendments", [])
                 for criterion in addition["criteria"]}
    criteria = {c["id"] for c in value["criteria"] if repo in c["repos"] and c["id"] not in added_ids}
    mandatory = {c["id"] for c in value["criteria"] if repo in c["repos"] and c["mandatory"]
                 and c["id"] not in added_ids}
    contributors = {}
    root = Path(value["repo_paths"][repo])
    exclusions = repo_read_excludes(value, repo)
    for item in items:
        state.relative_path(item["id"])
        for field in SLICE_FIELDS:
            require(field in item, f"Slice {item['id']} lacks {field}")
        state.text(item["title"], "slice title")
        require(type(item["parallel_allowed"]) is bool, "parallel_allowed must be boolean")
        for field in ("write_scope", "resources"):
            require(isinstance(item[field], list) and all(isinstance(x, str) and x for x in item[field]),
                    f"Slice {item['id']} {field} must be a list of strings")
        require(item["write_scope"], f"Slice {item['id']} needs a write_scope")
        for scope in item["write_scope"]:
            prefix = scope_prefix(scope)
            require(prefix or not exclusions, "Slice write scope intersects read_excludes")
            if prefix:
                guard_path(root.joinpath(*prefix), value, scope=True)
        require(isinstance(item["contributions"], list) and item["contributions"], "Slice needs contributions")
        for contribution in item["contributions"]:
            require(contribution.get("criterion_id") in criteria, "Contribution references unknown criterion")
            state.text(contribution.get("part"), "contribution part")
            contributors.setdefault(contribution["criterion_id"], set()).add(item["id"])
        require(isinstance(item["depends_on"], list) and set(item["depends_on"]) <= ids
                and item["id"] not in item["depends_on"], f"Slice {item['id']} has invalid depends_on")
        for check in item["targeted_checks"]:
            require(isinstance(check, dict), "targeted_checks entries must be objects")
            require(("command" in check) != ("argv" in check), "Slice check needs exactly one of command or argv")
            state.text(check.get("verification"), "slice check verification")
    carried_repo_scope(value, repo, schedule, lineage_cache=lineage_cache)
    if (value.get("original_review_base", {}).get("repo") == repo
            and not any(item.get("repo") == repo and item.get("slice_id") is None
                        for item in value.get("budget_continuity", []))):
        run_root = next((parent for parent in path.parents if parent.name == value["run_id"]), None)
        require(value.get("_contract_path") or run_root is not None,
                "Slice-only schedule requires its run directory")
        contract_path = value.get("_contract_path") or str(run_root / "contract.json")
        _, owners, changed = slice_only_review_base(value, repo, contract_path, None,
                                                     value["original_review_base"]["first_touch_baseline"])
        by_id = {item["id"]: item for item in items}
        names = source_names(value, repo)
        for changed_path in changed:
            matches = [identifier for identifier, item in by_id.items()
                       if in_scope(changed_path, item["write_scope"], names)]
            require(matches == [owners[changed_path]],
                    f"Slice-only predecessor path lacks its approved owner: {changed_path}")
    require(mandatory <= set(contributors), "Mandatory criteria without any slice contribution: "
            + ", ".join(sorted(mandatory - set(contributors))))
    for deliverable in value.get("deliverables", {}).get(repo, []):
        scope = delivery_scope(deliverable)
        if scope and scope["scope"] == "slice":
            identifier = scope["slice_id"]
            require(identifier in ids and any(identifier in contributors.get(criterion, [])
                                               for criterion in deliverable["criterion_ids"]),
                    "Deliverable slice must exist and contribute to a linked criterion")
    for item in items:
        _, pending = deliverable_selection(value, repo, item)
        pending_paths = {entry["path"] for entry in value.get("deliverables", {}).get(repo, [])
                         if entry["id"] in pending and delivery_scope(entry)}
        require(not any(pending_paths.intersection(check.get("input_paths", []))
                        for check in value["pre_review_checks"][repo]),
                "Shared pre-review check uses a pending deliverable; use a required gate")
    cross = {cid for cid, owners in contributors.items() if len(owners) > 1}
    require(set(schedule.get("cross_slice_criteria", [])) == cross,
            "cross_slice_criteria must list exactly the criteria that several slices contribute to: "
            + ", ".join(sorted(cross)))
    # Topological levels (Kahn); a cycle leaves slices unplaced.
    remaining = {item["id"]: set(item["depends_on"]) for item in items}
    by_id = {item["id"]: item for item in items}
    levels, done = [], set()
    while remaining:
        ready = sorted(i for i, deps in remaining.items() if deps <= done)
        require(ready, "Slice dependencies contain a cycle")
        levels.append(ready)
        done |= set(ready)
        for i in ready:
            del remaining[i]
    groups = []
    for level in levels:
        pending = list(level)
        while pending:
            batch = [pending.pop(0)]
            for candidate in list(pending):
                if len(batch) >= concurrency:
                    break
                members = [by_id[i] for i in batch] + [by_id[candidate]]
                if all(m["parallel_allowed"] for m in members) and not any(
                        scopes_overlap(x, y) for a in members for b in members if a is not b
                        for x in a["write_scope"] for y in b["write_scope"]) and not any(
                        set(a["resources"]) & set(b["resources"]) for a in members for b in members if a is not b):
                    batch.append(candidate)
                    pending.remove(candidate)
            groups.append(batch)
    return schedule, {"groups": groups, "cross_slice_criteria": sorted(cross), "schedule_sha256": schedule_hash}
