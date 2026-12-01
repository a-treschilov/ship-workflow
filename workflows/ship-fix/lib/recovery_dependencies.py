"""Validate cross-repository dependencies for a reserved repair retry."""

from pathlib import Path
from typing import Any, Callable, NamedTuple


class RecoveryDependencyAccess(NamedTuple):
    bound: Callable[..., Any]
    event_manifest: Callable[..., Any]
    fix_amendment_records: Callable[..., Any]
    fresh: Callable[..., Any]
    guarded_exists: Callable[..., Any]
    guarded_load: Callable[..., Any]
    guarded_names: Callable[..., Any]
    guarded_resolve: Callable[..., Any]
    guarded_sha: Callable[..., Any]
    history: Callable[..., Any]
    read_policy: Callable[..., Any]
    repo_read_excludes: Callable[..., Any]
    require: Callable[..., Any]
    run_local_evidence_path: Callable[..., Any]
    spec: Callable[..., Any]
    state: Any
    timestamp: Callable[..., Any]
    validate_history: Callable[..., Any]


def validate_retry_predecessor_dependencies(
    contract_path, value, repo, predecessor, snapshots, *, through=None, access
):
    guarded_load = access.guarded_load
    require = access.require
    timestamp = access.timestamp
    if through is not None:
        require_no_retry_dependency_writers(
            contract_path, value, repo, snapshots, predecessor["at"], through, access=access
        )
    prior = predecessor.get("repo_recovery_dependencies")
    if prior is not None:
        require(prior == snapshots, "Retry dependencies changed since the preceding attempt")
        return
    for name, snapshot in snapshots.items():
        if name != repo:
            observed = guarded_load(snapshot["state_path"], value)
            require(
                timestamp(observed["at"]) <= timestamp(predecessor["at"]),
                f"Recovery dependency state advanced after the failed retry started: {name}",
            )


def validate_retry_dependencies(
    contract_path, value, repo, previous, finding_ids, snapshots, at, *, historical, access
):
    event_manifest = access.event_manifest
    fix_amendment_records = access.fix_amendment_records
    fresh = access.fresh
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    history = access.history
    require = access.require
    run_local_evidence_path = access.run_local_evidence_path
    timestamp = access.timestamp
    root = Path(contract_path).parent
    require(isinstance(snapshots, dict), "Retry dependency observations are missing")
    criteria = list(value.get("criteria", []))
    for registration in fix_amendment_records(contract_path, value):
        if timestamp(registration["at"]) <= timestamp(at):
            criteria.extend(registration["criteria"])
    findings = guarded_load(previous["review_path"], value)["findings"]
    selected = [item for item in findings if item.get("id") in finding_ids]
    require(len(selected) == len(set(finding_ids)), "Retry dependency findings are missing")
    expected = {repo}
    for finding in selected:
        for identifier in finding.get("criterion_ids", []):
            criterion = next(
                (item for item in criteria if item.get("id") == identifier and repo in item["repos"]), None
            )
            require(criterion is not None, "Retry dependency criterion is missing")
            expected.update(criterion["repos"])
    require(set(snapshots) == expected, "Retry dependency observations are incomplete")
    paths = []
    for name, snapshot in snapshots.items():
        require(name in value["repos"] and isinstance(snapshot, dict), "Invalid retry dependency")
        path = run_local_evidence_path(snapshot.get("state_path"), root, value, "Retry dependency state")
        observed_events = history(root / name, value)
        require(
            any(
                guarded_resolve(item, value) == guarded_resolve(path, value) for _, item, _ in observed_events
            )
            and guarded_sha(path, value) == snapshot.get("state_sha256"),
            "Retry dependency state changed",
        )
        event = guarded_load(path, value)
        require(
            event_manifest(value, name, event) == snapshot.get("source"), "Retry dependency source changed"
        )
        if not historical:
            require(
                guarded_resolve(observed_events[-1][1], value) == guarded_resolve(path, value),
                "Retry dependency state is stale",
            )
            scope = sorted(set(event.get("scope", [])) | set(event.get("source_scope", [])))
            fresh(value, name, event["source_manifest"], scope, event.get("excludes", []))
        paths.extend([str(path), event["source_manifest"]])
    return paths


def repo_retry_dependency_snapshots(contract_path, value, repo, finding_ids, *, require_current=True, access):
    """Capture the current lifecycle states and source of repositories used by the findings."""
    bound = access.bound
    event_manifest = access.event_manifest
    guarded_exists = access.guarded_exists
    guarded_load = access.guarded_load
    guarded_names = access.guarded_names
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    history = access.history
    read_policy = access.read_policy
    repo_read_excludes = access.repo_read_excludes
    require = access.require
    spec = access.spec
    state = access.state
    validate_history = access.validate_history
    root = Path(contract_path).parent
    require(repo in value["repos"], "Unknown recovery evidence repo")
    events = history(root / repo, value)
    require(events, "Recovery evidence requires repository history")
    findings = guarded_load(events[-1][2]["review_path"], value)["findings"]
    selected = [item for item in findings if item.get("id") in finding_ids]
    require(len(selected) == len(set(finding_ids)), "Recovery finding is missing")
    repositories = {repo}
    for finding in selected:
        for criterion_id in finding.get("criterion_ids", []):
            repositories.update(spec(value, repo, criterion_id).get("repos", []))
    snapshots = {}
    for name in sorted(repositories):
        require(name in value["repos"], "Recovery finding has an unknown dependency")
        observed_events = history(root / name, value)
        require(observed_events, f"Recovery dependency has no state: {name}")
        state_path, observed = observed_events[-1][1:]
        bound(value, name, observed)
        if name != repo and require_current:
            audited = validate_history(contract_path, name)
            require(
                audited["state_sha256"] == guarded_sha(state_path, value),
                f"Recovery dependency history changed: {name}",
            )
            telemetry = root / "telemetry"
            for entry in guarded_names(telemetry, value):
                if not entry.endswith("-start.json"):
                    continue
                phase_start = guarded_load(telemetry / entry, value)
                if phase_start.get("repo") not in {None, name} or phase_start.get("phase") not in {
                    "implement",
                    "review-fix",
                    "gate-fix",
                }:
                    continue
                phase_end_path = telemetry / entry.replace("-start.json", "-end.json")
                require(
                    guarded_exists(phase_end_path, value), f"Recovery dependency has an open writer: {name}"
                )
                phase_end = guarded_load(phase_end_path, value)
                require(
                    phase_end.get("start_sha256") == guarded_sha(telemetry / entry, value),
                    f"Recovery dependency writer boundaries mismatch: {name}",
                )
        scope = sorted(set(observed.get("scope", [])) | set(observed.get("source_scope", [])))
        capture = state.capture(
            value["repo_paths"][name],
            scope,
            observed.get("excludes", []),
            repo_read_excludes(value, name),
            policies=read_policy(value),
        )
        if require_current:
            require(
                capture == event_manifest(value, name, observed),
                f"Recovery dependency source differs from its state: {name}",
            )
        snapshots[name] = {
            "state_path": str(guarded_resolve(state_path, value)),
            "state_sha256": guarded_sha(state_path, value),
            "source": capture,
        }
    return snapshots


def require_no_retry_dependency_writers(contract_path, value, repo, snapshots, start_at, end_at, *, access):
    """Reject writers that overlap the complete observation interval."""
    guarded_exists = access.guarded_exists
    guarded_load = access.guarded_load
    guarded_names = access.guarded_names
    guarded_sha = access.guarded_sha
    require = access.require
    timestamp = access.timestamp
    telemetry = Path(contract_path).parent / "telemetry"
    dependencies = set(snapshots) - {repo}
    if not dependencies:
        return
    for name in guarded_names(telemetry, value):
        if not name.endswith("-start.json"):
            continue
        path = telemetry / name
        start = guarded_load(path, value)
        if (
            start.get("repo") not in dependencies | {None}
            or start.get("phase") not in {"implement", "review-fix", "gate-fix"}
            or timestamp(start["at"]) > timestamp(end_at)
        ):
            continue
        end_path = telemetry / name.replace("-start.json", "-end.json")
        require(guarded_exists(end_path, value), "Recovery dependency writer overlaps observation")
        end = guarded_load(end_path, value)
        require(
            end.get("event") == "phase-end"
            and start.get("event") == "phase-start"
            and end.get("start_sha256") == guarded_sha(path, value)
            and all(
                end.get(key) == start.get(key)
                for key in ("run_id", "workflow", "repo", "phase_id", "phase", "session_id", "slice_id")
            )
            and end.get("status") in {"passed", "failed", "blocked", "interrupted"}
            and timestamp(end.get("at")) >= timestamp(start.get("at")),
            "Recovery dependency writer boundary changed",
        )
        finished = end.get("repair_source", {}).get("observed_at", end.get("at"))
        require(
            timestamp(finished) >= timestamp(end["at"]), "Recovery dependency observation time is invalid"
        )
        require(timestamp(finished) <= timestamp(start_at), "Recovery dependency writer overlaps observation")
