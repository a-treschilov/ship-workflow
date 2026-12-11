"""Repository review-fix recovery and evidence validation."""

from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any, NamedTuple


class RepoRecoveryAccess(NamedTuple):
    END_REASONS: Any
    VERSION: Any
    absolute_file: Any
    agent_operation_seals: Any
    bound: Any
    check_input_status: Any
    check_repair_capsule: Any
    contract: Any
    digest: Any
    event_manifest: Any
    guard_path: Any
    guarded_exists: Any
    guarded_load: Any
    guarded_names: Any
    guarded_resolve: Any
    guarded_sha: Any
    history: Any
    in_scope: Any
    inspect_failed_repo_retry: Any
    manifest: Any
    pending_repo_recovery: Any
    prepare_repo_retry_continuation: Any
    prior_lifecycle_event: Any
    read_policy: Any
    repo_partial_recovery: Any
    repo_read_excludes: Any
    repo_retry_continuation_declaration: Any
    repo_retry_dependency_snapshots: Any
    require: Any
    require_no_retry_dependency_writers: Any
    require_unreserved: Any
    review_budget_status: Any
    run_local_evidence_path: Any
    scope_input: Any
    seal_files: Any
    sha: Any
    source_names: Any
    state: Any
    timestamp: Any
    validate_history: Any
    validate_retry_dependencies: Any
    validate_retry_predecessor_dependencies: Any


def repo_partial_recovery(contract_path, value, repo, events, phase_id, retry_id, capsule_path=None, *, historical=False, access):
    """Build the recovery declaration exclusively from recorded observations."""
    END_REASONS = access.END_REASONS
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    bound = access.bound
    check_repair_capsule = access.check_repair_capsule
    event_manifest = access.event_manifest
    guard_path = access.guard_path
    guarded_exists = access.guarded_exists
    guarded_load = access.guarded_load
    guarded_names = access.guarded_names
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    in_scope = access.in_scope
    manifest = access.manifest
    require = access.require
    run_local_evidence_path = access.run_local_evidence_path
    scope_input = access.scope_input
    seal_files = access.seal_files
    source_names = access.source_names
    state = access.state
    timestamp = access.timestamp
    root = Path(contract_path).parent
    require(len(events) >= 2 and events[-2][2].get("status") == "needs-fix"
            and events[-1][2].get("status") == "blocked", "Recovery needs adjacent needs-fix and blocked states")
    require(value.get("telemetry_policy", {}).get("repair_phase_required") and not value.get("from_review"),
            "Recovery requires repo repair telemetry")
    for identifier in (phase_id, retry_id):
        require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", identifier)
                and identifier not in {".", ".."}, "Invalid recovery phase ID")
    require(phase_id != retry_id, "Retry phase ID must be unique")
    prior_path, prior = events[-2][1:]
    blocked_path, blocked = events[-1][1:]
    for key in ("scope", "scope_path", "source_scope", "source_scope_path", "excludes", "baseline_dir",
                "initial_manifest", "review_path", "review_fingerprint", "latest_review_round",
                "current_author_agent_id", "original_agent_id", "review_fix_count", "review_fix_limit"):
        require(prior.get(key) == blocked.get(key), f"Blocked state changed {key}")
    if not historical:
        for path_key, scope_key in (("scope_path", "scope"), ("source_scope_path", "source_scope")):
            require(scope_input(blocked.get(path_key, blocked["scope_path"]), value)
                    == sorted(blocked.get(scope_key, blocked["scope"])), f"Stale {path_key}")
    telemetry = root / "telemetry"
    start_path, end_path = [absolute_file(telemetry / f"{phase_id}-{suffix}.json", value)
                            for suffix in ("start", "end")]
    start, end = [guarded_load(path, value) for path in (start_path, end_path)]
    expected = {"schema_version": VERSION, "run_id": value["run_id"], "workflow": value["workflow"],
                "repo": repo, "phase_id": phase_id, "phase": "review-fix", "action": "review-fix",
                "previous_state_sha256": guarded_sha(prior_path, value),
                "round": prior["latest_review_round"], "slice_id": None}
    for boundary in (start, end):
        require(guarded_resolve(boundary.get("previous_state_path"), value) == guarded_resolve(prior_path, value),
                "Interrupted repair phase previous state path mismatch")
        for key, expected_value in expected.items():
            require(boundary.get(key) == expected_value, f"Interrupted repair phase {key} mismatch")
    require(start.get("event") == "phase-start"
            and end.get("event") == "phase-end" and end.get("start_sha256") == guarded_sha(start_path, value)
            and start.get("session_id") == end.get("session_id")
            and end.get("status") in {"blocked", "failed", "interrupted"}
            and end.get("end_reason") in END_REASONS - {"done"}, "Invalid interrupted repair phase")
    old_author = prior.get("current_author_agent_id") or prior.get("original_agent_id")
    author = end.get("agent_id")
    state.text(author, "actual interrupted repair author")
    require(start.get("agent_id") == old_author, "Interrupted repair author mismatch")
    paths = [str(contract_path), str(prior_path), str(blocked_path), str(start_path), str(end_path),
             prior["source_manifest"], blocked["source_manifest"], prior["review_path"]]
    paths += access.agent_operation_seals(contract_path, value, end)
    if start.get("capsule_path"):
        require(value.get("author_rotation") == "capsule" and author != old_author
                and start.get("capsule_path") == end.get("capsule_path"), "Invalid interrupted handoff")
        capsule_paths = check_repair_capsule(contract_path, value, repo, start["capsule_path"], events[:-1],
                                             old_author, prior["source_fingerprint"], require_local_manifest=True)
        require(all(start.get(field) == end.get(field) == guarded_sha(path, value)
                    for field, path in zip(("capsule_sha256", "capsule_manifest_sha256"), capsule_paths)),
                "Interrupted capsule seal mismatch")
        paths += capsule_paths
    else:
        require(author == old_author, "Interrupted author changed without capsule")
    before, partial = event_manifest(value, repo, prior), event_manifest(value, repo, blocked)
    captures = [record.get("repair_source") for record in (start, end)]
    for capture, expected_manifest in zip(captures, (before, partial)):
        require(isinstance(capture, dict) and capture.get("contract_sha256") == guarded_sha(contract_path, value)
                and capture.get("manifest") == expected_manifest, "Interrupted repair source observation mismatch")
    require(timestamp(prior["at"]) <= timestamp(start["at"]) <= timestamp(captures[0]["observed_at"])
            <= timestamp(end["at"]) <= timestamp(captures[1]["observed_at"]) <= timestamp(blocked["at"]),
            "Interrupted repair observation times do not match states")
    require(before["head"] == partial["head"], "Partial repair changed Git HEAD")
    names = source_names(value, repo)
    changed = names.changed(before, partial)
    require(changed and changed <= names.keys(prior["scope"]), "Partial repair changed unowned source")
    patterns = value.get("write_scope", {}).get(repo, prior["scope"])
    if before["head"] is None:
        require(all(not any(c in path for c in "*?[]") and not path.endswith("/") for path in patterns)
                and names.keys(patterns) <= names.keys(prior["scope"])
                and names.keys(patterns) <= names.keys(before["files"])
                and names.keys(patterns) <= names.keys(partial["files"]),
                "Non-Git partial repair lacks exact write-scope observations")
    require(all(in_scope(path, patterns, names) for path in changed), "Partial repair changed source outside write scope")
    initial = manifest(value, repo, prior["initial_manifest"])
    initial_files = names.files(initial["files"])
    initial_changed = names.changed(initial, partial) & names.keys(prior["scope"])
    for path in initial_changed:
        baseline = state.baseline_record(Path(value["repo_paths"][repo]), Path(prior["baseline_dir"]), path,
                                         guard=lambda item: guard_path(item, value))
        require(baseline is not None and baseline.get("state") == initial_files.get(names.key(path), state.MISSING)
                and state.file_state(state.safe_path(Path(prior["baseline_dir"]), baseline["path"],
                                                     guard=lambda item: guard_path(item, value))) == baseline["state"],
                "Partial repair first-touch baseline differs from run start")
    checkpoint_path = run_local_evidence_path(end.get("checkpoint_path"), root, value, "Partial checkpoint")
    require(guarded_sha(checkpoint_path, value) == end.get("checkpoint_sha256"), "Partial checkpoint seal mismatch")
    checkpoint = guarded_load(checkpoint_path, value)
    bound(value, repo, checkpoint)
    findings = guarded_load(prior["review_path"], value)
    bound(value, repo, findings)
    older_reviews = [guarded_load(event["review_path"], value) for _, _, event in events[:-2]
                     if event.get("status") in {"needs-fix", "reviewed"}
                     and event.get("review_path") and event["review_path"] != prior["review_path"]
                     and not event.get("budget_grant_applied") and not event.get("deferral_applied")]
    state.findings(findings, repo, prior["latest_review_round"], before, older_reviews)
    require(prior.get("review_fingerprint") == before["fingerprint"], "Partial repair review is stale")
    state.applied(checkpoint, findings)
    require(not checkpoint["applied"], "Partial checkpoint reports completed findings")
    deferred = set(prior.get("deferred_finding_ids", []))
    finding_ids = {item["id"] for item in findings["findings"]} - deferred
    require(finding_ids and {item["id"] for item in checkpoint["failed"]} == finding_ids
            and {item["id"] for item in checkpoint["skipped"]} == deferred,
            "Partial checkpoint finding set mismatch")
    paths.append(str(checkpoint_path))
    retry_start_path = telemetry / f"{retry_id}-start.json"
    retry_start = (guarded_load(retry_start_path, value) if guarded_exists(retry_start_path, value) else None)
    retry_boundary = timestamp(retry_start["at"]) if retry_start else datetime.now(timezone.utc)
    for name in guarded_names(telemetry, value):
        if not name.endswith("-start.json") or name in {start_path.name, retry_start_path.name}:
            continue
        other_path = telemetry / name
        other = guarded_load(other_path, value)
        if (other.get("phase") not in {"implement", "review-fix", "gate-fix"}
                or other.get("repo") not in {None, repo}):
            continue
        other_end_path = telemetry / name.replace("-start.json", "-end.json")
        other_start = timestamp(other.get("at"))
        if other_start >= retry_boundary:
            continue
        if guarded_exists(other_end_path, value):
            other_end = guarded_load(other_end_path, value)
            finish = timestamp(other_end.get("repair_source", {}).get("observed_at", other_end.get("at")))
            require(finish <= timestamp(prior["at"]),
                    "Another writer overlaps the partial repair")
        else:
            raise ValueError("Open writer overlaps the partial repair")
    if value.get("author_rotation", "resume") == "capsule":
        require(capsule_path, "Actual partial author capsule is required")
        paths += check_repair_capsule(contract_path, value, repo, capsule_path, events, author,
                                      partial["fingerprint"], require_local_manifest=True)
    else:
        require(not capsule_path, "Resume policy does not use a handoff capsule")
    return {"schema_version": VERSION, "kind": "ship-repo-partial-repair-recovery-v1",
            "run_id": value["run_id"], "repo": repo, "phase_id": phase_id, "retry_phase_id": retry_id,
            "author_agent_id": author, "capsule_path": capsule_path, "before_fingerprint": before["fingerprint"],
            "partial_fingerprint": partial["fingerprint"], "finding_ids": sorted(finding_ids),
            "changed_paths": sorted(changed),
            "artifact_hashes": seal_files([str(guarded_resolve(p, value)) for p in paths], value)}


def inspect_failed_repo_retry(contract_path, value, repo, events, start_path, *, visited=None, access):
    """Validate a failed reserved retry and return its actual author and sealed inputs."""
    END_REASONS = access.END_REASONS
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    bound = access.bound
    event_manifest = access.event_manifest
    guarded_exists = access.guarded_exists
    guarded_load = access.guarded_load
    guarded_names = access.guarded_names
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    inspect_failed_repo_retry = access.inspect_failed_repo_retry
    repo_partial_recovery = access.repo_partial_recovery
    repo_retry_continuation_declaration = access.repo_retry_continuation_declaration
    require = access.require
    require_no_retry_dependency_writers = access.require_no_retry_dependency_writers
    run_local_evidence_path = access.run_local_evidence_path
    seal_files = access.seal_files
    state = access.state
    timestamp = access.timestamp
    validate_retry_dependencies = access.validate_retry_dependencies
    validate_retry_predecessor_dependencies = access.validate_retry_predecessor_dependencies
    root = Path(contract_path).parent
    start_path = absolute_file(start_path, value)
    start = guarded_load(start_path, value)
    phase_id = start.get("phase_id")
    require(isinstance(phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id)
            and phase_id not in {".", ".."}
            and start_path == root / "telemetry" / f"{phase_id}-start.json",
            "Invalid reserved retry start path")
    visited = set(visited or ())
    require(phase_id not in visited, "Reserved retry chain contains a cycle")
    visited.add(phase_id)
    recovery_path = run_local_evidence_path(start.get("repair_recovery_path"), root, value,
                                            "Repo partial repair recovery")
    require(guarded_sha(recovery_path, value) == start.get("repair_recovery_sha256"),
            "Reserved partial recovery changed")
    recovery = guarded_load(recovery_path, value)
    bound(value, repo, recovery)
    if recovery.get("kind") == "ship-repo-partial-repair-recovery-v1":
        rebuilt = repo_partial_recovery(contract_path, value, repo, events, recovery.get("phase_id"),
                                        phase_id, recovery.get("capsule_path"), historical=True)
    else:
        require(recovery.get("kind") == "ship-repo-partial-retry-continuation-v1",
                "Unsupported reserved recovery declaration")
        previous_id = recovery.get("failed_phase_id")
        require(isinstance(previous_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", previous_id)
                and previous_id not in {".", ".."}, "Invalid predecessor retry phase ID")
        predecessor_path = root / "telemetry" / f"{previous_id}-start.json"
        predecessor = inspect_failed_repo_retry(contract_path, value, repo, events, predecessor_path,
                                                visited=visited)
        rebuilt = repo_retry_continuation_declaration(contract_path, value, repo, events, predecessor,
                                                       phase_id, recovery.get("capsule_path"))
        predecessor_end = guarded_load(root / "telemetry" / f"{previous_id}-end.json", value)
        require(timestamp(predecessor_end["repair_source"]["observed_at"]) <= timestamp(start["at"]),
                "Retry continuation overlaps its predecessor")
        for name in guarded_names(root / "telemetry", value):
            if not name.endswith("-start.json"):
                continue
            other_path = root / "telemetry" / name
            if str(other_path) in predecessor["artifact_hashes"] or other_path == start_path:
                continue
            other = guarded_load(other_path, value)
            if (other.get("phase") in {"implement", "review-fix", "gate-fix"}
                    and other.get("repo") in {None, repo}
                    and timestamp(predecessor_end["repair_source"]["observed_at"]) <= timestamp(other.get("at"))
                    <= timestamp(start["at"])):
                raise ValueError("Another writer overlaps the retry continuation")
    require(recovery == rebuilt, "Reserved recovery declaration does not match its observations")
    end_path = absolute_file(root / "telemetry" / f"{phase_id}-end.json", value)
    end = guarded_load(end_path, value)
    previous_path, previous = events[-1][1:]
    expected = {"schema_version": VERSION, "run_id": value["run_id"], "workflow": value["workflow"],
                "repo": repo, "phase_id": phase_id, "phase": "review-fix", "action": "review-fix",
                "previous_state_sha256": guarded_sha(previous_path, value),
                "round": previous["latest_review_round"], "slice_id": None,
                "capsule_path": recovery.get("capsule_path")}
    require(all(guarded_resolve(boundary.get("previous_state_path"), value)
                == guarded_resolve(previous_path, value) for boundary in (start, end))
            and all(all(boundary.get(k) == v for k, v in expected.items()) for boundary in (start, end))
            and start.get("event") == "phase-start" and end.get("event") == "phase-end"
            and start.get("agent_id") == recovery["author_agent_id"]
            and end.get("start_sha256") == guarded_sha(start_path, value)
            and start.get("session_id") == end.get("session_id")
            and end.get("status") in {"blocked", "failed", "interrupted"}
            and end.get("end_reason") in END_REASONS - {"done"},
            "Invalid failed reserved retry boundaries")
    author = end.get("agent_id")
    state.text(author, "actual retry author")
    require((author != recovery["author_agent_id"]) if recovery.get("capsule_path")
            else (author == recovery["author_agent_id"]), "Failed retry author mismatch")
    partial = event_manifest(value, repo, previous)
    captures = [boundary.get("repair_source") for boundary in (start, end)]
    for capture in captures:
        require(isinstance(capture, dict) and capture.get("contract_sha256") == guarded_sha(contract_path, value)
                and capture.get("manifest") == partial, "Failed retry source observation mismatch")
    require(timestamp(previous["at"]) <= timestamp(start["at"]) <= timestamp(captures[0]["observed_at"])
            <= timestamp(end["at"]) <= timestamp(captures[1]["observed_at"]) <= datetime.now(timezone.utc),
            "Failed retry observation times invalid")
    for name in guarded_names(root / "telemetry", value):
        if not name.endswith("-start.json"):
            continue
        other_path = root / "telemetry" / name
        if other_path == start_path or str(guarded_resolve(other_path, value)) in recovery["artifact_hashes"]:
            continue
        other = guarded_load(other_path, value)
        if (other.get("phase") not in {"implement", "review-fix", "gate-fix"}
                or other.get("repo") not in {None, repo}
                or timestamp(other.get("at")) > timestamp(captures[1]["observed_at"])):
            continue
        other_end_path = other_path.with_name(name.replace("-start.json", "-end.json"))
        require(guarded_exists(other_end_path, value), "Open writer overlaps the failed retry")
        other_end = guarded_load(other_end_path, value)
        require(timestamp(other_end.get("repair_source", {}).get("observed_at", other_end.get("at")))
                <= timestamp(start["at"]), "Another writer overlaps the failed retry")
    checkpoint_path = run_local_evidence_path(end.get("checkpoint_path"), root, value, "Retry checkpoint")
    require(guarded_sha(checkpoint_path, value) == end.get("checkpoint_sha256"),
            "Failed retry checkpoint seal mismatch")
    checkpoint = guarded_load(checkpoint_path, value)
    bound(value, repo, checkpoint)
    findings = guarded_load(previous["review_path"], value)
    state.applied(checkpoint, findings)
    require(not checkpoint["applied"]
            and {item["id"] for item in checkpoint["failed"]} == set(recovery["finding_ids"])
            and {item["id"] for item in checkpoint["skipped"]} == set(previous.get("deferred_finding_ids", [])),
            "Failed retry checkpoint does not retain all unfinished findings")
    paths = [str(start_path), str(end_path), str(recovery_path), str(checkpoint_path),
             *recovery["artifact_hashes"]]
    paths += access.agent_operation_seals(contract_path, value, end)
    if recovery.get("kind") == "ship-repo-partial-retry-continuation-v1":
        snapshots = start.get("repo_recovery_dependencies")
        require(snapshots is not None and snapshots == end.get("repo_recovery_dependencies"),
                "Failed retry dependency observations differ")
        require_no_retry_dependency_writers(contract_path, value, repo, snapshots, start["at"],
                                             end["repair_source"]["observed_at"])
        predecessor = guarded_load(root / "telemetry" / f"{recovery['failed_phase_id']}-start.json", value)
        validate_retry_predecessor_dependencies(contract_path, value, repo, predecessor, snapshots, through=start["at"])
        paths += validate_retry_dependencies(contract_path, value, repo, previous, recovery["finding_ids"],
                                             snapshots, start["at"], historical=True)
    if recovery.get("capsule_path"):
        capsule = guarded_load(recovery["capsule_path"], value)
        for field, path in (("capsule_sha256", recovery["capsule_path"]),
                            ("capsule_manifest_sha256", capsule["manifest_path"])):
            require(start.get(field) == end.get(field) == guarded_sha(path, value),
                    "Failed retry capsule seal mismatch")
    return {"phase_id": phase_id, "author_agent_id": author, "finding_ids": recovery["finding_ids"],
            "source_fingerprint": partial["fingerprint"],
            "artifact_hashes": seal_files([str(guarded_resolve(path, value)) for path in paths], value)}


def repo_retry_continuation_declaration(contract_path, value, repo, events, inspected, retry_id, capsule_path, *, access):
    VERSION = access.VERSION
    check_repair_capsule = access.check_repair_capsule
    guarded_resolve = access.guarded_resolve
    require = access.require
    seal_files = access.seal_files
    paths = list(inspected["artifact_hashes"])
    if value.get("author_rotation", "resume") == "capsule":
        require(capsule_path, "Actual retry author capsule is required")
        require(str(guarded_resolve(capsule_path, value)) not in inspected["artifact_hashes"],
                "Retry capsule was already used")
        paths += check_repair_capsule(contract_path, value, repo, capsule_path, events,
                                      inspected["author_agent_id"], inspected["source_fingerprint"],
                                      require_local_manifest=True)
    else:
        require(not capsule_path, "Resume policy does not use a handoff capsule")
    return {"schema_version": VERSION, "kind": "ship-repo-partial-retry-continuation-v1",
            "run_id": value["run_id"], "repo": repo, "phase_id": inspected["phase_id"],
            "failed_phase_id": inspected["phase_id"], "retry_phase_id": retry_id,
            "author_agent_id": inspected["author_agent_id"], "capsule_path": capsule_path,
            "source_fingerprint": inspected["source_fingerprint"], "finding_ids": inspected["finding_ids"],
            "artifact_hashes": seal_files(paths, value)}


def prepare_repo_retry_continuation(contract_path, value, repo, events, failed_phase_id, retry_id, capsule_path=None, *, access):
    """Prepare a declaration for the next attempt against the unchanged blocked source."""
    check_input_status = access.check_input_status
    event_manifest = access.event_manifest
    guarded_load = access.guarded_load
    guarded_names = access.guarded_names
    guarded_resolve = access.guarded_resolve
    inspect_failed_repo_retry = access.inspect_failed_repo_retry
    pending_repo_recovery = access.pending_repo_recovery
    read_policy = access.read_policy
    repo_read_excludes = access.repo_read_excludes
    repo_retry_continuation_declaration = access.repo_retry_continuation_declaration
    repo_retry_dependency_snapshots = access.repo_retry_dependency_snapshots
    require = access.require
    review_budget_status = access.review_budget_status
    state = access.state
    timestamp = access.timestamp
    validate_retry_predecessor_dependencies = access.validate_retry_predecessor_dependencies
    for identifier in (failed_phase_id, retry_id):
        require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", identifier)
                and identifier not in {".", ".."}, "Invalid recovery phase ID")
    require(failed_phase_id != retry_id, "Retry phase ID must be unique")
    telemetry = Path(contract_path).parent / "telemetry"
    pending = pending_repo_recovery(contract_path, value, repo, events)
    require(pending and pending[1].get("phase_id") == failed_phase_id,
            "Failed retry does not hold the current reservation")
    inspected = inspect_failed_repo_retry(contract_path, value, repo, events, pending[0])
    budget = review_budget_status(contract_path, repo)
    require(budget["used_passes"] < budget["limit"], "Reserved review-fix pass exceeds budget")
    require(budget["source_matches_state"], "Current source differs from blocked state")
    latest = events[-1][2]
    stale = [item.get("check_id") for item in check_input_status(value, repo, latest)
             if item.get("status") == "stale"]
    require(not stale, "Stale check inputs: " + ", ".join(stale))
    scope = sorted(set(latest.get("scope", [])) | set(latest.get("source_scope", [])))
    current = state.capture(value["repo_paths"][repo], scope, latest.get("excludes", []),
                            repo_read_excludes(value, repo), policies=read_policy(value))
    require(current == event_manifest(value, repo, latest), "Current source capture differs from blocked state")
    dependencies = repo_retry_dependency_snapshots(contract_path, value, repo, inspected["finding_ids"])
    validate_retry_predecessor_dependencies(contract_path, value, repo, pending[1], dependencies,
                                            through=datetime.now(timezone.utc).isoformat())
    end = guarded_load(telemetry / f"{failed_phase_id}-end.json", value)
    end_at = timestamp(end["repair_source"]["observed_at"])
    for name in guarded_names(telemetry, value):
        if not name.endswith(("-start.json", "-end.json")):
            continue
        path = telemetry / name
        boundary = guarded_load(path, value)
        require(boundary.get("phase_id") != retry_id, "Retry phase ID already used")
        if (name.endswith("-start.json") and boundary.get("phase") in {"implement", "review-fix", "gate-fix"}
                and boundary.get("repo") in {None, repo} and timestamp(boundary.get("at")) >= end_at):
            raise ValueError("Another writer started after the failed retry")
        if capsule_path and boundary.get("capsule_path"):
            require(guarded_resolve(boundary["capsule_path"], value) != guarded_resolve(capsule_path, value),
                    "Retry capsule was already used")
    return repo_retry_continuation_declaration(contract_path, value, repo, events, inspected, retry_id, capsule_path)


def review_fix_next(contract_path, repo, capsule_path=None, blocked_phase_id=None, retry_phase_id=None, *, failed_retry_phase_id=None, access):
    """Describe the next repo review repair without changing run state."""
    check_input_status = access.check_input_status
    check_repair_capsule = access.check_repair_capsule
    contract = access.contract
    digest = access.digest
    event_manifest = access.event_manifest
    guarded_exists = access.guarded_exists
    guarded_load = access.guarded_load
    guarded_names = access.guarded_names
    guarded_sha = access.guarded_sha
    history = access.history
    prepare_repo_retry_continuation = access.prepare_repo_retry_continuation
    prior_lifecycle_event = access.prior_lifecycle_event
    read_policy = access.read_policy
    repo_partial_recovery = access.repo_partial_recovery
    repo_read_excludes = access.repo_read_excludes
    require = access.require
    require_unreserved = access.require_unreserved
    review_budget_status = access.review_budget_status
    scope_input = access.scope_input
    sha = access.sha
    state = access.state
    validate_history = access.validate_history
    result = {"status": "blocked", "action": None, "role": None, "inputs": {}}
    try:
        if failed_retry_phase_id is not None:
            require(blocked_phase_id is None and retry_phase_id, "Continuation needs one failed retry and new ID")
            value = contract(contract_path)
            require_unreserved(value, contract_path, repo)
            audit = validate_history(contract_path, repo)
            events = history(Path(contract_path).parent / repo)
            require(events and audit["state_sha256"] == guarded_sha(events[-1][1], value),
                    "State changed during recovery inspection")
            declaration = prepare_repo_retry_continuation(
                contract_path, value, repo, events, failed_retry_phase_id, retry_phase_id, capsule_path)
            budget = review_budget_status(contract_path, repo)
            result.update(status="ready", action="spawn" if capsule_path else "resume", role="implementer",
                          budget=budget, recovery=declaration,
                          inputs={"state": str(events[-1][1]), "state_sha256": guarded_sha(events[-1][1], value),
                                  "review": events[-1][2]["review_path"],
                                  "current_author_agent_id": declaration["author_agent_id"]})
            return result
        if blocked_phase_id is not None or retry_phase_id is not None:
            value = contract(contract_path)
            require(repo in value["repos"], "Unknown recovery repo")
            require_unreserved(value, contract_path, repo)
            audit = validate_history(contract_path, repo)
            budget = review_budget_status(contract_path, repo)
            require(not budget["exhausted"], "Review-fix budget exhausted")
            require(budget["source_matches_state"], "Current source differs from blocked state")
            events = history(Path(contract_path).parent / repo)
            require(audit["state_sha256"] == budget["state_sha256"] == sha(events[-1][1]),
                    "State changed during recovery inspection")
            latest = events[-1][2]
            stale_inputs = [item.get("check_id") for item in check_input_status(value, repo, latest)
                            if item.get("status") == "stale"]
            require(not stale_inputs, "Stale check inputs: " + ", ".join(stale_inputs))
            scope = sorted(set(latest.get("scope", [])) | set(latest.get("source_scope", [])))
            current = state.capture(value["repo_paths"][repo], scope, latest.get("excludes", []),
                                    repo_read_excludes(value, repo), policies=read_policy(value))
            require(current == event_manifest(value, repo, latest),
                    "Current source capture differs from the blocked state")
            declaration = repo_partial_recovery(contract_path, value, repo, events, blocked_phase_id,
                                                retry_phase_id, capsule_path)
            findings = guarded_load(events[-2][2]["review_path"], value)["findings"]
            deferred = set(events[-2][2].get("deferred_finding_ids", []))
            budget.update(open_finding_ids=sorted(item["id"] for item in findings), open_findings=findings,
                          repair_finding_ids=declaration["finding_ids"], deferred_finding_ids=sorted(deferred),
                          findings_by_severity={severity: sum(item.get("severity") == severity for item in findings)
                                                for severity in ("Critical", "Warning", "Suggestion")})
            telemetry = Path(contract_path).parent / "telemetry"
            require(not guarded_exists(telemetry / f"{retry_phase_id}-end.json", value),
                    "Retry phase ID already used")
            for name in guarded_names(telemetry, value):
                if not name.endswith("-start.json"):
                    continue
                start = guarded_load(telemetry / name, value)
                require(start.get("phase_id") != retry_phase_id, "Retry phase ID already used")
                if start.get("repo") == repo and start.get("repair_recovery_path") and start.get("slice_id") is None:
                    other = guarded_load(start["repair_recovery_path"], value)
                    require(other.get("kind") != "ship-repo-partial-repair-recovery-v1"
                            or other.get("phase_id") != blocked_phase_id, "Partial repair already has a retry")
            result.update(status="ready", action="spawn" if capsule_path else "resume", role="implementer",
                          budget=budget, recovery=declaration,
                          inputs={"state": str(events[-1][1]), "state_sha256": sha(events[-1][1]),
                                  "review": events[-2][2]["review_path"], "current_author_agent_id":
                                  declaration["author_agent_id"]})
            return result
        summary = digest(contract_path, repo)
        require(summary["status"] == "ok", str(summary.get("errors", "Digest failed")))
        stale_inputs = [item.get("check_id") for item in summary.get("check_inputs", [])
                        if item.get("status") == "stale"]
        require(not stale_inputs, "Stale check inputs: " + ", ".join(stale_inputs))
        budget = review_budget_status(contract_path, repo)
        result["budget"] = budget
        require(Path(summary["artifacts"]["state"]).resolve() == Path(budget["state_path"]).resolve(),
                "State changed during inspection")
        value = contract(contract_path)
        require_unreserved(value, contract_path, repo)
        events = history(Path(contract_path).parent / repo)
        require(events and events[-1][1].resolve() == Path(budget["state_path"]).resolve()
                and sha(events[-1][1]) == budget["state_sha256"], "State changed during inspection")
        previous = events[-1][2]
        result["inputs"] = {"contract": str(Path(contract_path).resolve()), "state": budget["state_path"],
                            "state_sha256": budget["state_sha256"], "review": previous.get("review_path"),
                            "review_round": previous.get("latest_review_round"),
                            "repo_path": value["repo_paths"][repo], "baseline_dir": previous.get("baseline_dir"),
                            "source_manifest": previous.get("source_manifest"), "scope": previous.get("scope_path"),
                            "source_scope": previous.get("source_scope_path"), "matrix": previous.get("matrix_path"),
                            "scope_amendment": previous.get("scope_amendment_path"),
                            "deliverable_manifest": previous.get("deliverable_manifest_path"),
                            "deferred_finding_ids": previous.get("deferred_finding_ids", []),
                            "review_deferral_paths": previous.get("review_deferral_paths", []),
                            "amendments": [item["path"] for item in value.get("_amendments", [])]}
        require(previous.get("status") in {"needs-fix", "capped"}, "Expected needs-fix or capped state")
        if previous["status"] == "capped":
            require(len(events) > 1 and prior_lifecycle_event(events)[2].get("status") == "needs-fix",
                    "Capped state does not follow needs-fix")
        require(previous.get("review_path") and budget["open_finding_ids"], "Review findings are missing")
        require(budget["source_matches_state"], budget.get("next_step", "Source differs from the recorded state"))
        require(previous.get("scope_path"), "Missing scope_path")
        for field, recorded in (("scope_path", "scope"), ("source_scope_path", "source_scope")):
            path = previous.get(field, previous["scope_path"])
            expected = previous.get(recorded, previous.get("scope", []))
            require(scope_input(path, value) == sorted(expected), f"Stale {field}")
        if budget["exhausted"]:
            result.update(action="record-capped" if previous["status"] == "needs-fix" else "request-budget-decision",
                          blocker={"code": "budget-exhausted", "message": "Review-fix budget exhausted"})
            return result
        require(previous["status"] == "needs-fix", "Capped state requires an applied budget grant")
        require(not value.get("from_review"), "From-review requires author handoff")
        require(previous.get("matrix_path"), "Completion matrix is missing")
        author = previous.get("current_author_agent_id") or previous.get("original_agent_id")
        state.text(author, "current author")
        result["role"] = "implementer"
        result["inputs"]["current_author_agent_id"] = author
        telemetry = Path(contract_path).parent / "telemetry"
        for name in guarded_names(telemetry, value):
            if not name.endswith("-start.json"):
                continue
            start = guarded_load(telemetry / name, value)
            require(isinstance(start, dict), f"Invalid phase start: {name}")
            if (start.get("repo") == repo and start.get("phase") == "review-fix"
                    and start.get("action") == "review-fix" and start.get("slice_id") is None
                    and start.get("previous_state_path") == budget["state_path"]
                    and start.get("previous_state_sha256") == budget["state_sha256"]):
                end = telemetry / (name[:-len("-start.json")] + "-end.json")
                require(guarded_exists(end, value), f"Review repair phase is still open: {name}")
        if value.get("author_rotation", "resume") == "capsule":
            if not capsule_path:
                result["blocker"] = {"code": "capsule-required", "message": "Current author capsule is required"}
                return result
            require(value.get("telemetry_policy", {}).get("repair_phase_required"),
                    "Capsule handoff requires repair phase policy")
            paths = check_repair_capsule(contract_path, value, repo, capsule_path, events, author,
                                         previous["source_fingerprint"], require_local_manifest=True)
            result["inputs"].update(capsule=paths[0], capsule_manifest=paths[1])
            action = "spawn"
        else:
            action = "resume"
        latest = history(Path(contract_path).parent / repo)
        require(latest and latest[-1][1].resolve() == events[-1][1].resolve()
                and sha(latest[-1][1]) == budget["state_sha256"], "State changed during inspection")
        result.update(status="ready", action=action)
    except (ValueError, OSError, KeyError, TypeError) as error:
        result["blocker"] = {"code": "invalid-input", "message": str(error)}
    return result
