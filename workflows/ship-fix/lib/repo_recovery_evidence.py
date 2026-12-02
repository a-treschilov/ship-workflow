"""Repository review-fix recovery and evidence validation."""

from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any, NamedTuple


class RepoRecoveryEvidenceAccess(NamedTuple):
    VERSION: Any
    absolute_file: Any
    bound: Any
    event_manifest: Any
    fix_amendment_records: Any
    fresh: Any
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
    repo_partial_recovery: Any
    repo_retry_continuation_declaration: Any
    repo_retry_dependency_snapshots: Any
    repo_retry_observation_paths: Any
    require: Any
    require_no_retry_dependency_writers: Any
    run_local_evidence_path: Any
    source_names: Any
    state: Any
    timestamp: Any
    validate_retry_dependencies: Any
    validate_retry_predecessor_dependencies: Any


def repo_retry_evidence_context(contract_path, value, repo, retry_id, finding_id, *, access):
    """Capture the active retry and every repository needed by one finding."""
    guarded_exists = access.guarded_exists
    guarded_load = access.guarded_load
    guarded_sha = access.guarded_sha
    history = access.history
    pending_repo_recovery = access.pending_repo_recovery
    repo_retry_dependency_snapshots = access.repo_retry_dependency_snapshots
    require = access.require
    run_local_evidence_path = access.run_local_evidence_path
    root = Path(contract_path).parent
    require(repo in value["repos"], "Unknown recovery evidence repo")
    events = history(root / repo, value)
    require(events, "Recovery evidence requires repository history")
    pending = pending_repo_recovery(contract_path, value, repo, events)
    require(pending and pending[1].get("phase_id") == retry_id, "Recovery evidence phase is not reserved")
    telemetry = root / "telemetry"
    require(not guarded_exists(telemetry / f"{retry_id}-end.json", value),
            "Recovery evidence requires an open retry phase")
    declaration_path = run_local_evidence_path(pending[1].get("repair_recovery_path"), root, value,
                                               "Repo partial retry continuation")
    declaration = guarded_load(declaration_path, value)
    require(declaration.get("kind") == "ship-repo-partial-retry-continuation-v1",
            "Recovery evidence requires a retry continuation")
    require(finding_id in declaration.get("finding_ids", []), "Finding is not part of the reserved retry")
    findings = guarded_load(events[-1][2]["review_path"], value)["findings"]
    finding = next((item for item in findings if item.get("id") == finding_id), None)
    require(finding is not None, "Recovery finding is missing")
    snapshots = repo_retry_dependency_snapshots(contract_path, value, repo, [finding_id])
    start_dependencies = pending[1].get("repo_recovery_dependencies")
    require(isinstance(start_dependencies, dict)
            and all(start_dependencies.get(name) == snapshot for name, snapshot in snapshots.items()),
            "Recovery dependencies changed since retry start")
    require(snapshots[repo]["source"]["fingerprint"] == declaration["source_fingerprint"],
            "Recovery evidence source differs from the reserved retry")
    return {"retry_phase_id": retry_id, "retry_start_sha256": guarded_sha(pending[0], value),
            "finding_id": finding_id, "verification_kind": finding["verification_kind"],
            "contract_sha256": guarded_sha(contract_path, value), "repositories": snapshots}


def repo_retry_observation_paths(value, repo, evidence, finding_id, retry_start_path, *, historical=False, access):
    """Validate evidence against a source-bound observation inside a retry."""
    absolute_file = access.absolute_file
    bound = access.bound
    event_manifest = access.event_manifest
    fix_amendment_records = access.fix_amendment_records
    fresh = access.fresh
    guarded_exists = access.guarded_exists
    guarded_load = access.guarded_load
    guarded_names = access.guarded_names
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    history = access.history
    manifest = access.manifest
    require = access.require
    require_no_retry_dependency_writers = access.require_no_retry_dependency_writers
    run_local_evidence_path = access.run_local_evidence_path
    state = access.state
    timestamp = access.timestamp
    root = Path(retry_start_path).parent.parent
    observation_id = evidence.get("recovery_observation_phase_id")
    require(isinstance(observation_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", observation_id)
            and observation_id not in {".", ".."}, "Finding evidence lacks a recovery observation phase")
    paths = [absolute_file(root / "telemetry" / f"{observation_id}-{suffix}.json", value)
             for suffix in ("start", "end")]
    start, end = [guarded_load(path, value) for path in paths]
    retry_start = guarded_load(retry_start_path, value)
    retry_id = retry_start["phase_id"]
    expected_phase = "checker" if evidence.get("kind") == "static" else "requirement-check"
    context = start.get("recovery_evidence_context")
    require(isinstance(context, dict) and context == end.get("recovery_evidence_context")
            and start.get("event") == "phase-start" and end.get("event") == "phase-end"
            and start.get("phase") == end.get("phase") == expected_phase
            and start.get("repo") == end.get("repo") == repo
            and start.get("run_id") == end.get("run_id") == value["run_id"]
            and start.get("workflow") == end.get("workflow") == value["workflow"]
            and start.get("phase_id") == end.get("phase_id") == observation_id
            and start.get("session_id") == end.get("session_id")
            and start.get("finding_id") == end.get("finding_id") == finding_id
            and start.get("recovery_phase_id") == end.get("recovery_phase_id") == retry_id
            and context.get("retry_phase_id") == retry_id and context.get("finding_id") == finding_id
            and context.get("verification_kind") == evidence.get("kind")
            and context.get("retry_start_sha256") == guarded_sha(retry_start_path, value)
            and context.get("contract_sha256") == guarded_sha(root / "contract.json", value)
            and end.get("start_sha256") == guarded_sha(paths[0], value)
            and end.get("status") == "passed", "Invalid recovery evidence phase")
    require(timestamp(retry_start["at"]) <= timestamp(start["at"])
            <= timestamp(start.get("recovery_evidence_observed_at"))
            <= timestamp(end["at"]) <= timestamp(end.get("recovery_evidence_observed_at")),
            "Recovery observation predates the retry")
    retry_end_path = root / "telemetry" / f"{retry_id}-end.json"
    retry_end = guarded_load(retry_end_path, value) if guarded_exists(retry_end_path, value) else None
    if retry_end is not None:
        require(timestamp(end["recovery_evidence_observed_at"]) <= timestamp(retry_end["at"]),
                "Recovery observation ended after retry")
    checkpoint = run_local_evidence_path(end.get("checkpoint_path"), root, value, "Recovery observation")
    require(guarded_sha(checkpoint, value) == end.get("checkpoint_sha256"),
            "Recovery observation checkpoint changed")
    observation = guarded_load(checkpoint, value)
    bound(value, repo, observation)
    require(observation.get("recovery_observation_phase_id") == observation_id,
            "Recovery observation checkpoint names a different phase")
    for field in ("claims", "kind", "producer", "status", "environment", "data_scope",
                  "before_manifest", "after_manifest", "artifact_paths"):
        require(observation.get(field) == evidence.get(field), "Recovery observation differs: " + field)
    fields = ("assertion",) if expected_phase == "checker" else ("command", "exit_code")
    for field in fields:
        require(observation.get(field) == evidence.get(field), "Recovery observation differs: " + field)
    if expected_phase == "checker":
        checker = end.get("agent_id")
        state.text(checker, "recovery checker agent ID")
        require(evidence.get("producer") == "checker" and checker != retry_start.get("agent_id")
                and (retry_end is None or checker != retry_end.get("agent_id")),
                "Recovery checker must be independent of the repair author")
        sites = observation.get("sites")
        require(isinstance(sites, list) and sites and all(isinstance(item, str) and item.strip() for item in sites),
                "Recovery checker inspection needs observed sites")
        for name in value["repos"]:
            for _, _, event in history(root / name, value):
                if timestamp(event["at"]) <= timestamp(start["at"]):
                    require(checker not in {event.get("original_agent_id"), event.get("current_author_agent_id"),
                                            event.get("author_agent_id")},
                            "Recovery checker must be independent of implementation authors")
    else:
        require(evidence.get("producer") == "orchestrator" and evidence.get("exit_code") == 0,
                "Recovery command did not pass independently")
    snapshots = context.get("repositories")
    require(isinstance(snapshots, dict) and repo in snapshots, "Recovery observation lacks source states")
    require_no_retry_dependency_writers(root / "contract.json", value, repo, snapshots,
                                        start["at"], end["recovery_evidence_observed_at"])
    retry_dependencies = retry_start.get("repo_recovery_dependencies")
    require(isinstance(retry_dependencies, dict)
            and all(retry_dependencies.get(name) == snapshot for name, snapshot in snapshots.items()),
            "Recovery observation dependency differs from retry start")
    previous_path = run_local_evidence_path(retry_start.get("previous_state_path"), root, value,
                                            "Recovery predecessor state")
    require(guarded_sha(previous_path, value) == retry_start.get("previous_state_sha256"),
            "Recovery predecessor state changed")
    previous = guarded_load(previous_path, value)
    inherited_paths = {str(guarded_resolve(path, value)) for path in previous.get("artifact_hashes", {})}
    declaration = guarded_load(retry_start["repair_recovery_path"], value)
    inherited_paths.update(str(guarded_resolve(path, value)) for path in declaration.get("artifact_hashes", {}))
    if expected_phase == "checker":
        for path in declaration.get("artifact_hashes", {}):
            artifact = Path(path)
            if (guarded_resolve(artifact.parent, value) != guarded_resolve(root / "telemetry", value)
                    or not artifact.name.endswith(("-start.json", "-end.json"))):
                continue
            boundary = guarded_load(artifact, value)
            if boundary.get("phase") in {"implement", "review-fix", "gate-fix"}:
                require(checker != boundary.get("agent_id"),
                        "Recovery checker must be independent of earlier repair authors")
    prior_phase_ids = {Path(path).name.removesuffix("-start.json")
                       for path in declaration.get("artifact_hashes", {})
                       if guarded_resolve(Path(path).parent, value) == guarded_resolve(root / "telemetry", value)
                       and path.endswith("-start.json")}
    for name in guarded_names(root / "telemetry", value):
        if not name.endswith("-end.json"):
            continue
        earlier = guarded_load(root / "telemetry" / name, value)
        if (earlier.get("repo") != repo or earlier.get("recovery_phase_id") not in prior_phase_ids
                or timestamp(earlier.get("at")) >= timestamp(start["at"]) or not earlier.get("checkpoint_path")):
            continue
        earlier_checkpoint = run_local_evidence_path(earlier["checkpoint_path"], root, value,
                                                      "Earlier recovery observation")
        earlier_start = absolute_file(root / "telemetry" / name.replace("-end.json", "-start.json"), value)
        require(earlier.get("start_sha256") == guarded_sha(earlier_start, value),
                "Earlier recovery observation phase changed")
        require(guarded_sha(earlier_checkpoint, value) == earlier.get("checkpoint_sha256"),
                "Earlier recovery observation changed")
        prior_observation = guarded_load(earlier_checkpoint, value)
        paths.extend([str(root / "telemetry" / name), str(earlier_start), str(earlier_checkpoint)])
        for artifact in prior_observation.get("artifact_paths", []):
            inherited_paths.add(str(guarded_resolve(absolute_file(artifact, value), value)))
            paths.append(artifact)
    require(not {str(guarded_resolve(absolute_file(path, value), value)) for path in evidence["artifact_paths"]}
            & inherited_paths, "Recovery finding evidence reuses an earlier artifact")
    findings = guarded_load(previous["review_path"], value)["findings"]
    finding = next((item for item in findings if item.get("id") == finding_id), None)
    require(finding is not None and finding.get("verification_kind") == evidence.get("kind"),
            "Recovery observation does not match the finding")
    criteria = list(value.get("criteria", []))
    for registration in fix_amendment_records(root / "contract.json", value):
        if timestamp(registration["at"]) <= timestamp(start["at"]):
            criteria.extend(registration["criteria"])
    expected_repos = {repo}
    for identifier in finding.get("criterion_ids", []):
        criterion = next((item for item in criteria if item.get("id") == identifier and repo in item["repos"]), None)
        require(criterion is not None, "Recovery finding criterion is missing")
        expected_repos.update(criterion["repos"])
    require(set(snapshots) == expected_repos, "Recovery dependency observations are incomplete")
    for name, snapshot in snapshots.items():
        require(name in value["repos"] and isinstance(snapshot, dict), "Unknown recovery dependency")
        state_path = run_local_evidence_path(snapshot.get("state_path"), root, value, "Recovery dependency state")
        events = history(root / name, value)
        require(any(guarded_resolve(path, value) == guarded_resolve(state_path, value) for _, path, _ in events)
                and guarded_sha(state_path, value) == snapshot.get("state_sha256"),
                "Recovery dependency state changed")
        observed = guarded_load(state_path, value)
        source = event_manifest(value, name, observed)
        require(source == snapshot.get("source"), "Recovery dependency observation changed")
        if not historical:
            require(guarded_resolve(events[-1][1], value) == guarded_resolve(state_path, value),
                    "Recovery dependency state is stale")
            scope = sorted(set(observed.get("scope", [])) | set(observed.get("source_scope", [])))
            fresh(value, name, observed["source_manifest"], scope, observed.get("excludes", []))
        paths.append(str(state_path))
    for field in ("before_manifest", "after_manifest"):
        require(manifest(value, repo, evidence[field]) == snapshots[repo]["source"],
                "Recovery evidence source differs from the observed source")
    paths.append(str(checkpoint))
    return [str(guarded_resolve(path, value)) for path in paths]


def validate_repo_finding_freshness(value, applied, start_path, settled_at, *, historical=False, access):
    absolute_file = access.absolute_file
    guarded_load = access.guarded_load
    guarded_sha = access.guarded_sha
    repo_retry_observation_paths = access.repo_retry_observation_paths
    require = access.require
    timestamp = access.timestamp
    start = guarded_load(start_path, value)
    digest = guarded_sha(start_path, value)
    recovery = guarded_load(start["repair_recovery_path"], value)
    continuation = recovery.get("kind") == "ship-repo-partial-retry-continuation-v1"
    paths = []
    for entry in applied["applied"]:
        for path in entry.get("evidence_paths", []):
            evidence = guarded_load(absolute_file(path, value), value)
            require(evidence.get("repo_repair_start_sha256") == digest
                    and timestamp(start["at"]) <= timestamp(evidence.get("repo_repair_recorded_at"))
                    <= timestamp(settled_at), "Finding evidence is not bound to the retry")
            if continuation:
                paths += repo_retry_observation_paths(value, start["repo"], evidence, entry["id"], start_path,
                                                      historical=historical)
    return paths


def validate_repo_partial_retry(contract_path, value, repo, events, recovery_path, retry_id, final, applied_path, *, historical=False, settled_at=None, access):
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    bound = access.bound
    event_manifest = access.event_manifest
    guarded_exists = access.guarded_exists
    guarded_load = access.guarded_load
    guarded_names = access.guarded_names
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    in_scope = access.in_scope
    inspect_failed_repo_retry = access.inspect_failed_repo_retry
    repo_partial_recovery = access.repo_partial_recovery
    repo_retry_continuation_declaration = access.repo_retry_continuation_declaration
    require = access.require
    require_no_retry_dependency_writers = access.require_no_retry_dependency_writers
    run_local_evidence_path = access.run_local_evidence_path
    source_names = access.source_names
    state = access.state
    timestamp = access.timestamp
    validate_retry_dependencies = access.validate_retry_dependencies
    validate_retry_predecessor_dependencies = access.validate_retry_predecessor_dependencies
    root = Path(contract_path).parent
    path = run_local_evidence_path(recovery_path, root, value, "Repo partial repair recovery")
    recovery = guarded_load(path, value)
    bound(value, repo, recovery)
    if recovery.get("kind") == "ship-repo-partial-retry-continuation-v1":
        failed_id = recovery.get("failed_phase_id")
        require(isinstance(failed_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", failed_id)
                and failed_id not in {".", ".."}, "Invalid predecessor retry phase ID")
        prior_start = root / "telemetry" / f"{failed_id}-start.json"
        inspected = inspect_failed_repo_retry(contract_path, value, repo, events, prior_start)
        rebuilt = repo_retry_continuation_declaration(contract_path, value, repo, events, inspected,
                                                       retry_id, recovery.get("capsule_path"))
        require(final == event_manifest(value, repo, events[-1][2]),
                "Retry continuation source differs from blocked state")
    else:
        rebuilt = repo_partial_recovery(contract_path, value, repo, events, recovery.get("phase_id"),
                                        retry_id, recovery.get("capsule_path"), historical=historical)
    require(recovery == rebuilt, "Repo partial repair recovery changed or has invalid bindings")
    telemetry = root / "telemetry"
    start_path, end_path = [absolute_file(telemetry / f"{retry_id}-{suffix}.json", value)
                            for suffix in ("start", "end")]
    start, end = [guarded_load(p, value) for p in (start_path, end_path)]
    previous_path, previous = events[-1][1:]
    expected = {"schema_version": VERSION, "run_id": value["run_id"], "workflow": value["workflow"],
                "repo": repo, "phase_id": retry_id, "phase": "review-fix", "action": "review-fix",
                "previous_state_sha256": guarded_sha(previous_path, value),
                "round": previous["latest_review_round"], "slice_id": None,
                "capsule_path": recovery.get("capsule_path")}
    require(all(guarded_resolve(record.get("previous_state_path"), value) == guarded_resolve(previous_path, value)
                for record in (start, end)), "Retry previous state path mismatch")
    require(all(all(record.get(k) == v for k, v in expected.items()) for record in (start, end))
            and start.get("event") == "phase-start" and end.get("event") == "phase-end"
            and start.get("agent_id") == recovery["author_agent_id"] and end.get("status") == "passed"
            and end.get("start_sha256") == guarded_sha(start_path, value)
            and start.get("session_id") == end.get("session_id")
            and end.get("repair_recovery_path") in {None, start.get("repair_recovery_path")}
            and guarded_resolve(start.get("repair_recovery_path"), value) == guarded_resolve(path, value)
            and start.get("repair_recovery_sha256") == guarded_sha(path, value), "Invalid retry phase binding")
    checkpoint = run_local_evidence_path(end.get("checkpoint_path"), root, value, "Retry applied checkpoint")
    applied_file = run_local_evidence_path(applied_path, root, value, "Retry applied result")
    require(guarded_resolve(checkpoint, value) == guarded_resolve(applied_file, value)
            and guarded_sha(checkpoint, value) == end.get("checkpoint_sha256"),
            "Retry checkpoint does not bind the applied result")
    author = end.get("agent_id")
    state.text(author, "retry author")
    require((author != recovery["author_agent_id"]) if recovery.get("capsule_path")
            else (author == recovery["author_agent_id"]), "Retry author mismatch")
    captures = [boundary.get("repair_source") for boundary in (start, end)]
    partial = event_manifest(value, repo, previous)
    for capture, expected_manifest in zip(captures, (partial, final)):
        require(isinstance(capture, dict) and capture.get("contract_sha256") == guarded_sha(contract_path, value)
                and capture.get("manifest") == expected_manifest, "Retry source observation mismatch")
    require(timestamp(previous["at"]) <= timestamp(start["at"]) <= timestamp(captures[0]["observed_at"])
            <= timestamp(end["at"]) <= timestamp(captures[1]["observed_at"]) <= datetime.now(timezone.utc),
            "Retry observation times invalid")
    if recovery.get("kind") == "ship-repo-partial-retry-continuation-v1":
        prior_end = guarded_load(telemetry / f"{recovery['failed_phase_id']}-end.json", value)
        require(timestamp(prior_end["repair_source"]["observed_at"]) <= timestamp(start["at"]),
                "Retry continuation overlaps its predecessor")
        snapshots = start.get("repo_recovery_dependencies")
        require(snapshots is not None and snapshots == end.get("repo_recovery_dependencies"),
                "Retry dependency observations differ")
        require_no_retry_dependency_writers(contract_path, value, repo, snapshots, start["at"],
                                             end["repair_source"]["observed_at"])
        predecessor = guarded_load(telemetry / f"{recovery['failed_phase_id']}-start.json", value)
        validate_retry_predecessor_dependencies(contract_path, value, repo, predecessor, snapshots, through=start["at"])
        dependency_paths = validate_retry_dependencies(contract_path, value, repo, previous,
            recovery["finding_ids"], snapshots, start["at"], historical=historical)
    else:
        dependency_paths = []
    settlement = timestamp(settled_at) if settled_at else datetime.now(timezone.utc)
    require(timestamp(captures[1]["observed_at"]) <= settlement, "Retry settlement predates observation")
    for name in guarded_names(telemetry, value):
        if not name.endswith("-start.json") or name in {start_path.name, f"{recovery['phase_id']}-start.json"}:
            continue
        other = guarded_load(telemetry / name, value)
        if (other.get("phase") not in {"implement", "review-fix", "gate-fix"}
                or other.get("repo") not in {None, repo}
                or timestamp(other.get("at")) >= settlement):
            continue
        other_end_path = telemetry / name.replace("-start.json", "-end.json")
        require(guarded_exists(other_end_path, value), "Open writer overlaps the retry")
        other_end = guarded_load(other_end_path, value)
        finish = timestamp(other_end.get("repair_source", {}).get("observed_at", other_end.get("at")))
        require(finish <= timestamp(start["at"]), "Another writer overlaps the retry")
    if recovery.get("capsule_path"):
        capsule = guarded_load(recovery["capsule_path"], value)
        for field, p in (("capsule_sha256", recovery["capsule_path"]),
                         ("capsule_manifest_sha256", capsule["manifest_path"])):
            require(start.get(field) == end.get(field) == guarded_sha(p, value), "Retry capsule changed")
    require(final["head"] == partial["head"], "Retry changed Git HEAD")
    changed = source_names(value, repo).changed(partial, final)
    require(changed <= source_names(value, repo).keys(previous["scope"]), "Retry changed unowned source")
    patterns = value.get("write_scope", {}).get(repo, previous["scope"])
    require(all(in_scope(p, patterns, source_names(value, repo)) for p in changed),
            "Retry changed source outside write scope")
    return [str(guarded_resolve(p, value)) for p in
            (path, start_path, end_path, checkpoint, *recovery["artifact_hashes"], *dependency_paths)], author, recovery
