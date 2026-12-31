"""Validate and register approved contract amendments."""

from datetime import datetime, timezone
from pathlib import Path
import copy
import hashlib
import importlib.util
import json
import re
from typing import Any, NamedTuple


class AmendmentsAccess(NamedTuple):
    VERSION: Any
    absolute_file: Any
    agent_operation_seals: Any
    amended_dependency_bindings: Any
    bound: Any
    check_seals: Any
    checked_slice_schedule: Any
    contract: Any
    event_manifest: Any
    fresh: Any
    guard_path: Any
    guarded_exists: Any
    guarded_load: Any
    guarded_names: Any
    guarded_resolve: Any
    guarded_sha: Any
    history: Any
    in_scope: Any
    manifest: Any
    read_policy: Any
    repo_read_excludes: Any
    require: Any
    require_independent_checker: Any
    require_unreserved: Any
    require_writable_run: Any
    run_local_evidence_path: Any
    source_names: Any
    state: Any
    timestamp: Any
    validate_fix_amendment_criteria: Any
    validate_fix_amendment_request: Any
    validate_history: Any


def scope_amendment(contract_path, value, repo, path, events, initial, *, access):
    """Validate a bounded, run-local addition without replacing the sealed schedule."""
    absolute_file = access.absolute_file
    bound = access.bound
    check_seals = access.check_seals
    checked_slice_schedule = access.checked_slice_schedule
    guard_path = access.guard_path
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    history = access.history
    in_scope = access.in_scope
    manifest = access.manifest
    read_policy = access.read_policy
    require = access.require
    source_names = access.source_names
    state = access.state
    timestamp = access.timestamp
    path = absolute_file(path, value)
    run = guarded_resolve(Path(contract_path).parent, value)
    require(guarded_resolve(path, value).is_relative_to(run), "Scope amendment must be run-local")
    amendment = guarded_load(path, value)
    bound(value, repo, amendment)
    require(amendment.get("approved_by") == "user", "Scope amendment requires user approval")
    state.text(amendment.get("user_authorization"), "scope amendment authorization")
    state.text(amendment.get("reason"), "scope amendment reason")
    require(amendment.get("contract_sha256") == guarded_sha(contract_path, value), "Scope amendment contract changed")
    declaration = value.get("slice_schedules", {}).get(repo, {})
    require(amendment.get("schedule_sha256") == declaration.get("sha256"), "Scope amendment schedule changed")
    schedule, _ = checked_slice_schedule(value, repo, declaration.get("path"))
    slices = schedule["slices"]
    anchor_path = absolute_file(amendment.get("previous_state_path"), value)
    require(guarded_resolve(anchor_path, value).is_relative_to(run), "Scope amendment state must be run-local")
    require(amendment.get("previous_state_sha256") == guarded_sha(anchor_path, value), "Scope amendment state changed")
    matches = [(i, event) for i, (_, event_path, event) in enumerate(events) if event_path == anchor_path]
    require(len(matches) == 1, "Scope amendment must reference repo history")
    index, anchor = matches[0]
    require(anchor.get("status") == "reviewed", "Scope amendment needs reviewed source")
    require(amendment.get("author_agent_id") == anchor.get("current_author_agent_id"), "Scope amendment author differs")
    require(timestamp(anchor["at"]) <= timestamp(amendment.get("approved_at")) <= datetime.now(timezone.utc),
            "Invalid scope amendment time")
    require(all(event.get("scope_amendment_path") == str(path) for _, _, event in events[index + 1:]),
            "Scope amendment is not linked through subsequent history")
    before_path = absolute_file(amendment.get("before_manifest"), value)
    require(str(before_path) == anchor.get("source_manifest") and
            amendment.get("before_manifest_sha256") == guarded_sha(before_path, value), "Scope amendment source changed")
    before = manifest(value, repo, before_path)
    require(before["fingerprint"] == anchor["source_fingerprint"] and before["head"] == initial["head"],
            "Scope amendment source is not the reviewed source")
    original_gate = guarded_load(absolute_file(anchor.get("slice_gate_path"), value), value)
    bound(value, repo, original_gate)
    check_seals(original_gate["artifact_hashes"], value)
    require(amendment.get("slice_states") == original_gate.get("slices"),
            "Scope amendment must bind all accepted slices")
    for identifier, expected_hash in amendment["slice_states"].items():
        state.relative_path(identifier)
        slice_events = history(run / repo / "slices" / identifier, value)
        require(slice_events and slice_events[-1][2].get("status") == "accepted" and
                guarded_sha(slice_events[-1][1], value) == expected_hash, "Scope amendment accepted slices changed")
    additions = amendment.get("paths")
    require(isinstance(additions, list) and additions and len(additions) == len(set(additions)),
            "Scope amendment needs unique paths")
    root = Path(value["repo_paths"][repo])
    names = source_names(value, repo)
    baseline_guard = lambda p: guard_path(p, value)
    for name in anchor.get("scope", []) + anchor.get("source_scope", []):
        guard_path(root / state.relative_path(name), value, scope=True)
    for name in additions:
        state.relative_path(name)
        require(not any(char in name for char in "*?[]"), "Scope amendment paths cannot be patterns")
        guard_path(root / name, value, scope=True)
    policies = read_policy(value)
    tracked = state.scoped_tracked_paths(
        root, additions, names.read_excludes,
        guard=(lambda path: state.guard_excluded_paths(path, policies, pinned=True)) if policies else None)
    require(len(names.keys(additions)) == len(additions), "Scope amendment needs unique source entries")
    before_files, initial_files = names.files(before["files"]), names.files(initial["files"])
    already_scoped = names.keys(anchor.get("scope", []) + anchor.get("source_scope", []))
    baseline_dir = guard_path(anchor["baseline_dir"], value)
    for name in additions:
        require(name in tracked, "Scope amendment path must be tracked")
        key = names.key(name)
        require(not any(in_scope(spelling, item["write_scope"], names)
                        for item in slices for spelling in {name, key}),
                "Scope amendment path belongs to an approved slice")
        require(key not in already_scoped,
                "Scope amendment path is already scoped")
        require(before_files.get(key, state.MISSING) == initial_files.get(key, state.MISSING),
                "Scope amendment cannot adopt pre-existing source drift")
        try:
            record = state.baseline_record(root, baseline_dir, name, guard=baseline_guard)
        except ValueError as error:
            raise ValueError("Scope amendment needs a matching first-touch baseline") from error
        require(record is not None and record.get("state") == initial_files.get(key) and
                state.file_state(state.safe_path(baseline_dir, record["path"], guard=baseline_guard)) == record["state"],
                "Scope amendment needs a matching first-touch baseline")
    return additions, [str(path), str(anchor_path), str(before_path), anchor["slice_gate_path"]]


def requirement_amendment(value, contract_path, path, previous_path, *, access):
    """Validate one explicit, run-local user amendment against its pre-cutover state."""
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    require = access.require
    state = access.state
    timestamp = access.timestamp
    root = guarded_resolve(Path(contract_path).parent, value)
    path = absolute_file(path, value)
    require(guarded_resolve(path, value).is_relative_to(root), "Amendment must be run-local")
    a = guarded_load(path, value)
    require(isinstance(a, dict) and a.get("schema_version") == VERSION
            and a.get("run_id") == value["run_id"] and a.get("workflow") == "ship",
            "Amendment belongs to a different run")
    require(value["workflow"] == "ship" and value["repos"] == [a.get("repo")],
            "Amendment supports exactly one included ship repo")
    require(a.get("contract_sha256") == guarded_sha(contract_path, value)
            and a.get("approved_snapshot_sha256") == value["plan_sha256"],
            "Amendment contract or snapshot mismatch")
    require(a.get("previous_state_path") == str(previous_path)
            and a.get("previous_state_sha256") == guarded_sha(previous_path, value), "Amendment state binding mismatch")
    require(a.get("approved_by") == "user", "Amendment needs user approval")
    for key in ("user_question", "user_answer", "reason"):
        state.text(a.get(key), "amendment " + key)
    require(timestamp(guarded_load(previous_path, value)["at"]) <= timestamp(a.get("approved_at"))
            <= datetime.now(timezone.utc), "Invalid amendment time")
    changes = a.get("changes")
    require(isinstance(changes, list) and len(changes) == 1, "Amendment must name exactly one criterion")
    change = changes[0]
    base_fields = {"criterion_id", "old_requirement", "old_verification", "new_requirement", "new_verification"}
    environment_fields = {"old_environment", "new_environment"}
    scope_fields = {"old_data_scope", "new_data_scope"}
    allowed_fields = {frozenset(base_fields), frozenset(base_fields | environment_fields),
                      frozenset(base_fields | scope_fields), frozenset(base_fields | environment_fields | scope_fields)}
    require(isinstance(change, dict) and frozenset(change) in allowed_fields, "Invalid amendment change")
    items = [c for c in value["criteria"] if c["id"] == change["criterion_id"] and a["repo"] in c["repos"]]
    require(len(items) == 1 and items[0]["requirement"] == change["old_requirement"]
            and items[0]["verification"] == change["old_verification"], "Amendment original criterion mismatch")
    state.text(change["new_requirement"], "amended requirement")
    state.text(change["new_verification"], "amended verification")
    if environment_fields <= set(change):
        require(items[0]["environment"] == change["old_environment"], "Amendment original environment mismatch")
        state.text(change["new_environment"], "amended environment")
    if scope_fields <= set(change):
        require(items[0]["data_scope"] == change["old_data_scope"], "Amendment original data_scope mismatch")
        state.text(change["new_data_scope"], "amended data_scope")
    require((change["new_requirement"], change["new_verification"]) !=
            (change["old_requirement"], change["old_verification"]), "Empty amendment")
    return a


def validate_fix_amendment_request(contract_path, value, approval, previous_sha256, *, access):
    """Check an approval against the current contract and every repository history."""
    VERSION = access.VERSION
    fresh = access.fresh
    guard_path = access.guard_path
    guarded_exists = access.guarded_exists
    guarded_load = access.guarded_load
    guarded_names = access.guarded_names
    guarded_sha = access.guarded_sha
    require = access.require
    require_unreserved = access.require_unreserved
    state = access.state
    timestamp = access.timestamp
    validate_fix_amendment_criteria = access.validate_fix_amendment_criteria
    validate_history = access.validate_history
    require(value["workflow"] == "fix", "Requirement additions require a fix run")
    require(isinstance(approval, dict) and approval.get("schema_version") == VERSION
            and approval.get("run_id") == value["run_id"] and approval.get("workflow") == "fix",
            "Amendment belongs to a different run")
    require(approval.get("contract_sha256") == guarded_sha(contract_path, value),
            "Amendment contract changed")
    require("previous_amendment_sha256" in approval
            and approval["previous_amendment_sha256"] == previous_sha256,
            "Amendment predecessor changed")
    require(approval.get("approved_by") == "user" and approval.get("decision") == "approve",
            "Amendment needs user approval")
    for field in ("user_question", "user_answer", "reason"):
        state.text(approval.get(field), "amendment " + field)
    approved_at = timestamp(approval.get("approved_at"))
    require(approved_at <= datetime.now(timezone.utc), "Invalid amendment time")
    anchors = approval.get("previous_states")
    require(isinstance(anchors, dict) and set(anchors) == set(value["repos"]),
            "Amendment must bind every repository")
    validate_fix_amendment_criteria(value, approval.get("criteria"))
    root = Path(contract_path).parent
    require(not guarded_exists(root / "completion.json", value), "Completed run cannot be amended")
    require_unreserved(value, contract_path)
    telemetry = guard_path(root / "telemetry", value)
    if guarded_exists(telemetry, value):
        for name in guarded_names(telemetry, value):
            if not name.endswith("-start.json"):
                continue
            start_path = guard_path(telemetry / name, value)
            start = guarded_load(start_path, value)
            end_path = guard_path(telemetry / (name[:-len("-start.json")] + "-end.json"), value)
            require(guarded_exists(end_path, value), "Amendment blocked by an open phase")
            end = guarded_load(end_path, value)
            require(start.get("event") == "phase-start" and end.get("event") == "phase-end"
                    and start.get("phase_id") == end.get("phase_id")
                    and start.get("run_id") == end.get("run_id") == value["run_id"]
                    and start.get("repo") == end.get("repo")
                    and start.get("phase") == end.get("phase")
                    and timestamp(start.get("at")) <= timestamp(end.get("at")),
                    "Amendment blocked by an invalid phase")
    for repo in value["repos"]:
        anchor = anchors[repo]
        require(isinstance(anchor, dict), "Invalid amendment state binding")
        audit = validate_history(contract_path, repo)
        require(anchor.get("path") == audit["state_path"] and anchor.get("sha256") == audit["state_sha256"]
                and anchor.get("history_sha256") == audit["history_sha256"],
                "Amendment repository history changed")
        current = guarded_load(audit["state_path"], value)
        require(timestamp(current["at"]) <= approved_at, "Amendment predates repository state")
        fresh(value, repo, current["source_manifest"],
              sorted(set(current["scope"]) | set(current["source_scope"])), current["excludes"])


def fix_amendment_records(contract_path, value, *, access):
    """Read registered fix additions from the coordinator's immutable history."""
    VERSION = access.VERSION
    guarded_load = access.guarded_load
    guarded_sha = access.guarded_sha
    history = access.history
    require = access.require
    run_local_evidence_path = access.run_local_evidence_path
    state = access.state
    timestamp = access.timestamp
    validate_fix_amendment_criteria = access.validate_fix_amendment_criteria
    if value["workflow"] != "fix":
        return []
    root = Path(contract_path).parent
    coordinator = value["repos"][0]
    events = history(root / coordinator, value)
    effective = copy.deepcopy(value)
    records = []
    previous_hash = None
    for index, (_, path, event) in enumerate(events):
        if event.get("fix_requirement_amendment_applied") is not True:
            continue
        require(index > 0, "Amendment registration must follow initialization")
        previous_path, previous = events[index - 1][1:]
        transient = {"at", "sequence", "artifact_hashes", "fix_requirement_amendment_path",
                     "fix_requirement_amendment_sha256", "fix_requirement_amendment_applied",
                     "budget_grant", "budget_grant_applied", "deferral_applied", "amendment_applied",
                     "gate_correction_reason"}
        require({k: v for k, v in event.items() if k not in transient}
                == {k: v for k, v in previous.items() if k not in transient},
                "Amendment registration changed lifecycle context")
        amendment_path = run_local_evidence_path(event.get("fix_requirement_amendment_path"), root,
                                                 value, "Requirement amendment")
        amendment_hash = guarded_sha(amendment_path, value)
        require(event.get("fix_requirement_amendment_sha256") == amendment_hash
                and event.get("artifact_hashes", {}).get(str(amendment_path)) == amendment_hash,
                "Amendment registration seal mismatch")
        approval = guarded_load(amendment_path, value)
        require(isinstance(approval, dict) and approval.get("schema_version") == VERSION
                and approval.get("run_id") == value["run_id"] and approval.get("workflow") == "fix"
                and approval.get("contract_sha256") == guarded_sha(contract_path, value)
                and "previous_amendment_sha256" in approval
                and approval["previous_amendment_sha256"] == previous_hash,
                "Invalid amendment identity or chain")
        require(approval.get("approved_by") == "user" and approval.get("decision") == "approve",
                "Amendment needs user approval")
        for field in ("user_question", "user_answer", "reason"):
            state.text(approval.get(field), "amendment " + field)
        approved_at = timestamp(approval.get("approved_at"))
        require(approved_at <= timestamp(event["at"]), "Amendment approved after registration")
        anchor_sequences = {}
        anchors = approval.get("previous_states")
        require(isinstance(anchors, dict) and set(anchors) == set(value["repos"]),
                "Amendment must bind every repository")
        for repo, anchor in anchors.items():
            require(isinstance(anchor, dict), "Invalid amendment state binding")
            candidates = history(root / repo, value)
            matches = [(state_path, record) for _, state_path, record in candidates
                       if str(state_path) == anchor.get("path")]
            require(len(matches) == 1 and guarded_sha(matches[0][0], value) == anchor.get("sha256")
                    and event.get("artifact_hashes", {}).get(str(matches[0][0])) == anchor["sha256"]
                    and timestamp(matches[0][1]["at"]) <= approved_at,
                    "Amendment state binding changed")
            for _, state_path, _ in candidates:
                require(event.get("artifact_hashes", {}).get(str(state_path)) == guarded_sha(state_path, value),
                        "Amendment history prefix changed")
                if state_path == matches[0][0]:
                    break
            anchor_sequences[repo] = next(seq for seq, state_path, _ in candidates if state_path == matches[0][0])
            if repo == coordinator:
                require(matches[0][0] == previous_path, "Amendment coordinator state changed")
            state.text(anchor.get("history_sha256"), "amendment history hash")
        validate_fix_amendment_criteria(effective, approval.get("criteria"))
        effective["criteria"].extend(copy.deepcopy(approval["criteria"]))
        records.append({"path": str(amendment_path), "sha256": amendment_hash,
                        "state_path": str(path), "at": event["at"], "anchor_sequences": anchor_sequences,
                        "criteria": copy.deepcopy(approval["criteria"])})
        previous_hash = amendment_hash
    return records


def register_fix_amendment(contract_path, approval, *, access):
    """Publish a user-approved addition and its coordinator history event under the run lock."""
    contract = access.contract
    guarded_exists = access.guarded_exists
    guarded_load = access.guarded_load
    guarded_sha = access.guarded_sha
    history = access.history
    read_policy = access.read_policy
    require = access.require
    require_writable_run = access.require_writable_run
    state = access.state
    validate_fix_amendment_request = access.validate_fix_amendment_request
    approval = copy.deepcopy(approval)
    value = contract(contract_path)
    registrations = value.get("_fix_amendments", [])
    if registrations and guarded_load(registrations[-1]["path"], value) == approval:
        latest = registrations[-1]
        return {key: latest[key] for key in ("path", "sha256", "state_path")}
    previous_hash = registrations[-1]["sha256"] if registrations else None
    validate_fix_amendment_request(contract_path, value, approval, previous_hash)
    root = Path(contract_path).parent
    coordinator = value["repos"][0]
    events = history(root / coordinator, value)
    previous_path, previous = events[-1][1:]
    sequence = len(registrations) + 1
    directory = root / "requirement-amendments"
    payload = (json.dumps(approval, indent=2, ensure_ascii=True) + "\n").encode()
    expected_hash = hashlib.sha256(payload).hexdigest()
    output = directory / f"{sequence}-{expected_hash}.json"
    require_writable_run(output, contract_path, value)
    if guarded_exists(output, value):
        require(guarded_load(output, value) == approval, "Unpublished amendment input differs")
    else:
        state.write_once(output, approval, pinned=bool(read_policy(value)))
    amendment_hash = guarded_sha(output, value)
    require(amendment_hash == expected_hash, "Amendment changed during registration")
    validate_fix_amendment_request(contract_path, value, approval, previous_hash)
    seals = dict(previous.get("artifact_hashes", {}))
    for repo in value["repos"]:
        anchor = approval["previous_states"][repo]
        for _, state_path, _ in history(root / repo, value):
            seals[str(state_path)] = guarded_sha(state_path, value)
            if str(state_path) == anchor["path"]:
                break
    seals[str(output)] = amendment_hash
    event = {**previous, "sequence": len(events) + 1, "at": datetime.now(timezone.utc).isoformat(),
             "fix_requirement_amendment_path": str(output),
             "fix_requirement_amendment_sha256": amendment_hash,
             "fix_requirement_amendment_applied": True, "artifact_hashes": seals}
    for field in ("budget_grant", "budget_grant_applied", "deferral_applied", "amendment_applied",
                  "gate_correction_reason"):
        event.pop(field, None)
    state.write_once(root / coordinator / f"state-{len(events) + 1}.json", event,
                     pinned=bool(read_policy(value)))
    return {"path": str(output), "sha256": amendment_hash,
            "state_path": str(root / coordinator / f"state-{len(events) + 1}.json")}


def requirement_amendment_suffix(value, criterion_id, *, access):
    """Amendment hashes at least as new as the last amendment that touched the criterion."""
    amendments = value.get("_amendments") or []
    touches = [i for i, applied in enumerate(amendments) if applied["criterion_id"] == criterion_id]
    return {amendments[touches[-1]]["sha256"]} if touches else set()


def amended_dependency_bindings(value, repo, record, criterion, *, historical=False, access):
    """Check all participating repositories against their current full lifecycle scope."""
    absolute_file = access.absolute_file
    event_manifest = access.event_manifest
    fresh = access.fresh
    guarded_sha = access.guarded_sha
    history = access.history
    manifest = access.manifest
    repo_read_excludes = access.repo_read_excludes
    require = access.require
    state = access.state
    dependencies = set(criterion["repos"]) - {repo}
    manifests = record.get("dependency_manifests", {})
    bindings = record.get("dependency_state_bindings", {})
    require(isinstance(manifests, dict) and dependencies <= set(manifests),
            "Missing cross-repo source binding")
    require(isinstance(bindings, dict) and set(bindings) == dependencies,
            "Missing cross-repo state bindings")
    paths = []
    root = Path(value["_contract_path"]).parent
    for dependency in sorted(dependencies):
        events = history(root / dependency, value)
        require(events, f"Missing dependency history: {dependency}")
        binding = bindings[dependency]
        require(isinstance(binding, dict), "Invalid cross-repo state binding")
        matches = [(path, event) for _, path, event in events if str(path) == binding.get("state_path")]
        require(len(matches) == 1 and guarded_sha(matches[0][0], value) == binding.get("state_sha256"),
                "Cross-repo state changed")
        state_path, observed = matches[0]
        if not historical:
            require(state_path == events[-1][1], "Cross-repo state is stale")
        scope = sorted(set(observed.get("scope", [])) | set(observed.get("source_scope", [])))
        require(scope, f"Missing dependency source scope: {dependency}")
        dependency_path = absolute_file(manifests[dependency], value)
        require(guarded_sha(dependency_path, value) == binding.get("manifest_sha256"),
                "Cross-repo manifest changed")
        final = manifest(value, dependency, dependency_path)
        state.match_source(final, event_manifest(value, dependency, observed), repo_read_excludes(value, dependency))
        if not historical:
            fresh(value, dependency, dependency_path, scope, observed.get("excludes", []))
        paths.extend([str(dependency_path), str(state_path)])
    return paths


def bind_amended_dependencies(value, repo, record, criterion, *, access):
    """Bind recorded dependency manifests to the current immutable repository states."""
    absolute_file = access.absolute_file
    amended_dependency_bindings = access.amended_dependency_bindings
    guarded_sha = access.guarded_sha
    history = access.history
    require = access.require
    require("dependency_state_bindings" not in record, "Dependency state bindings are generated by the helper")
    manifests = record.get("dependency_manifests", {})
    dependencies = set(criterion["repos"]) - {repo}
    require(isinstance(manifests, dict) and dependencies <= set(manifests), "Missing cross-repo source binding")
    root = Path(value["_contract_path"]).parent
    bindings = {}
    for dependency in sorted(dependencies):
        events = history(root / dependency, value)
        require(events, f"Missing dependency history: {dependency}")
        state_path = events[-1][1]
        manifest_path = absolute_file(manifests[dependency], value)
        bindings[dependency] = {"state_path": str(state_path), "state_sha256": guarded_sha(state_path, value),
                                "manifest_sha256": guarded_sha(manifest_path, value)}
    record["dependency_state_bindings"] = bindings
    return amended_dependency_bindings(value, repo, record, criterion)


def amended_execution_binding(value, repo, record, criterion, *, historical=False, access, snapshots=None):
    """Validate an added empirical requirement against the runner's sealed phase and result."""
    absolute_file = access.absolute_file
    amended_dependency_bindings = access.amended_dependency_bindings
    bound = access.bound
    check_seals = access.check_seals
    event_manifest = access.event_manifest
    snapshots = {} if snapshots is None else snapshots
    def guarded_load(path, current):
        key = str(Path(path))
        return snapshots[key]["value"] if key in snapshots else access.guarded_load(path, current)
    guarded_resolve = access.guarded_resolve
    def guarded_sha(path, current):
        key = str(Path(path))
        return snapshots[key]["sha256"] if key in snapshots else access.guarded_sha(path, current)
    history = access.history
    manifest = access.manifest
    repo_read_excludes = access.repo_read_excludes
    require = access.require
    run_local_evidence_path = access.run_local_evidence_path
    state = access.state
    timestamp = access.timestamp
    require(criterion["kind"] == "empirical", "Added static requirement needs checker inspection")
    root = Path(value["_contract_path"]).parent
    path = run_local_evidence_path(record.get("amended_execution_path"), root, value, "Requirement execution")
    execution = guarded_load(path, value)
    bound(value, repo, execution)
    require(execution.get("criterion_id") == criterion["id"], "Wrong requirement execution")
    matching = [item for item in value["_fix_amendments"] if criterion["id"] in
                {entry["id"] for entry in item["criteria"]}]
    require(len(matching) == 1 and execution.get("amendment_sha256") == matching[0]["sha256"]
            and record.get("amendment_sha256") == matching[0]["sha256"], "Wrong requirement amendment binding")
    for field in ("command", "exit_code", "before_manifest", "after_manifest", "dependency_manifests",
                  "dependency_state_bindings"):
        require(record.get(field) == execution.get(field), "Requirement execution differs: " + field)
    require(execution.get("artifact_paths") == record.get("artifact_paths"),
            "Requirement execution artifacts differ")
    start_path = run_local_evidence_path(execution.get("phase_start_path"), root, value, "Requirement phase")
    start = guarded_load(start_path, value)
    phase_id = start.get("phase_id")
    require(isinstance(phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id)
            and guarded_resolve(start_path, value) == guarded_resolve(root / "telemetry" / f"{phase_id}-start.json", value),
            "Invalid requirement phase")
    end_path = absolute_file(root / "telemetry" / f"{phase_id}-end.json", value)
    end = guarded_load(end_path, value)
    require(start.get("event") == "phase-start" and end.get("event") == "phase-end"
            and start.get("phase") == end.get("phase") == "requirement-check"
            and start.get("repo") == end.get("repo") == repo
            and start.get("run_id") == end.get("run_id") == value["run_id"]
            and matching[0]["sha256"] in start.get("fix_amendment_sha256s", [])
            and execution.get("phase_start_sha256") == guarded_sha(start_path, value)
            and end.get("start_sha256") == guarded_sha(start_path, value)
            and end.get("checkpoint_path") == str(path)
            and end.get("checkpoint_sha256") == guarded_sha(path, value)
            and end.get("status") == ("passed" if execution.get("exit_code") == 0 else "failed"),
            "Requirement execution phase is not bound to its result")
    snapshot = start.get("fix_checker_state")
    require(isinstance(snapshot, dict), "Requirement phase lacks a source binding")
    snapshot_path = run_local_evidence_path(snapshot.get("path"), root, value, "Requirement source state")
    require(guarded_resolve(snapshot_path.parent, value) == guarded_resolve(root / repo, value)
            and guarded_sha(snapshot_path, value) == snapshot.get("sha256")
            and any(guarded_resolve(path, value) == guarded_resolve(snapshot_path, value)
                    for _, path, _ in history(root / repo, value)),
            "Requirement source state changed")
    source = event_manifest(value, repo, guarded_load(snapshot_path, value))
    require(source["fingerprint"] == snapshot.get("source_fingerprint"), "Requirement source fingerprint changed")
    for field in ("before_manifest", "after_manifest"):
        state.match_source(manifest(value, repo, execution[field]), source, repo_read_excludes(value, repo))
    require(timestamp(start["at"]) >= timestamp(matching[0]["at"])
            and timestamp(end["at"]) >= timestamp(start["at"]), "Requirement phase predates amendment")
    hashes = execution.get("artifact_hashes")
    expected = {execution["before_manifest"], execution["after_manifest"], *execution["artifact_paths"],
                *execution.get("dependency_manifests", {}).values()}
    require(isinstance(hashes, dict) and set(hashes) == expected, "Requirement execution artifacts are incomplete")
    check_seals(hashes, value)
    dependencies = amended_dependency_bindings(value, repo, record, criterion, historical=historical)
    return [str(path), str(start_path), str(end_path), matching[0]["path"], matching[0]["state_path"], *dependencies]


def amended_static_binding(value, repo, record, criterion, *, historical=False, access):
    """Bind a static added requirement to the independent checker's returned inspection."""
    absolute_file = access.absolute_file
    amended_dependency_bindings = access.amended_dependency_bindings
    bound = access.bound
    event_manifest = access.event_manifest
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    history = access.history
    manifest = access.manifest
    repo_read_excludes = access.repo_read_excludes
    require = access.require
    require_independent_checker = access.require_independent_checker
    run_local_evidence_path = access.run_local_evidence_path
    state = access.state
    timestamp = access.timestamp
    require(criterion["kind"] == "static" and record.get("producer") == "checker",
            "Added static requirement needs checker inspection")
    root = Path(value["_contract_path"]).parent
    path = run_local_evidence_path(record.get("checker_inspection_path"), root, value, "Checker inspection")
    inspection = guarded_load(path, value)
    bound(value, repo, inspection)
    for field in ("claims", "kind", "producer", "status", "assertion", "environment", "data_scope",
                  "before_manifest", "after_manifest", "artifact_paths", "dependency_manifests", "amendment_sha256"):
        require(record.get(field) == inspection.get(field), "Checker inspection differs: " + field)
    state.text(inspection.get("assertion"), "checker assertion")
    sites = inspection.get("sites")
    require(isinstance(sites, list) and sites and all(isinstance(site, str) and site.strip() for site in sites),
            "Checker inspection needs observed sites")
    matching = [item for item in value["_fix_amendments"] if criterion["id"] in
                {entry["id"] for entry in item["criteria"]}]
    require(len(matching) == 1 and inspection.get("amendment_sha256") == matching[0]["sha256"],
            "Wrong requirement amendment binding")
    phase_id = inspection.get("checker_phase_id")
    require(isinstance(phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id), "Invalid checker phase ID")
    start_path = absolute_file(root / "telemetry" / f"{phase_id}-start.json", value)
    end_path = absolute_file(root / "telemetry" / f"{phase_id}-end.json", value)
    start, end = guarded_load(start_path, value), guarded_load(end_path, value)
    operation_bound = (value.get("telemetry_policy", {}).get("agent_checker_required") is True
                       and record.get("checker_operation_bound") is True)
    require(start.get("phase") == end.get("phase") == "checker"
            and start.get("event") == "phase-start" and end.get("event") == "phase-end"
            and start.get("repo") == end.get("repo") == repo
            and start.get("run_id") == end.get("run_id") == value["run_id"]
            and matching[0]["sha256"] in start.get("fix_amendment_sha256s", [])
            and end.get("start_sha256") == guarded_sha(start_path, value)
            and (operation_bound or (end.get("checkpoint_path") == str(path)
                                     and end.get("checkpoint_sha256") == guarded_sha(path, value)))
            and end.get("status") == "passed" and isinstance(end.get("agent_id"), str) and end["agent_id"].strip(),
            "Checker phase does not bind the inspection")
    require_independent_checker(value, end["agent_id"])
    require(timestamp(start["at"]) >= timestamp(matching[0]["at"])
            and timestamp(end["at"]) >= timestamp(start["at"]), "Checker phase predates amendment")
    snapshot = start.get("fix_checker_state")
    require(isinstance(snapshot, dict), "Checker phase lacks a source binding")
    snapshot_path = run_local_evidence_path(snapshot.get("path"), root, value, "Checker source state")
    require(guarded_resolve(snapshot_path.parent, value) == guarded_resolve(root / repo, value)
            and guarded_sha(snapshot_path, value) == snapshot.get("sha256")
            and any(guarded_resolve(candidate, value) == guarded_resolve(snapshot_path, value)
                    for _, candidate, _ in history(root / repo, value)),
            "Checker source state changed")
    source = event_manifest(value, repo, guarded_load(snapshot_path, value))
    require(source["fingerprint"] == snapshot.get("source_fingerprint"), "Checker source fingerprint changed")
    for field in ("before_manifest", "after_manifest"):
        state.match_source(manifest(value, repo, record[field]), source, repo_read_excludes(value, repo))
    operation_seals = []
    if operation_bound:
        spec = importlib.util.spec_from_file_location("ship_amended_inspection_proof",
                                                     Path(__file__).with_name("agent_amended_inspection.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        operation_seals = module.verify(value, repo, inspection, criterion, matching[0], start, end, source,
                                        access=access)
    dependencies = amended_dependency_bindings(value, repo, record, criterion, historical=historical)
    return [str(path), str(start_path), str(end_path), str(snapshot_path), matching[0]["path"],
            matching[0]["state_path"], *dependencies, *operation_seals]
