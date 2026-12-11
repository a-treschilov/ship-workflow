"""Validate repair phases and author handoffs."""

from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any, NamedTuple


class RepairPhaseAccess(NamedTuple):
    VERSION: Any
    absolute_file: Any
    agent_operation_seals: Any
    guarded_load: Any
    guarded_sha: Any
    history: Any
    require: Any
    state: Any
    timestamp: Any


class CapsuleHandoffAccess(NamedTuple):
    check_repair_capsule: Any
    require: Any
    state: Any


class CheckRepairCapsuleAccess(NamedTuple):
    absolute_file: Any
    bound: Any
    guarded_load: Any
    guarded_resolve: Any
    require: Any
    run_local_evidence_path: Any
    state: Any


class PhaseBindingRecoveryAccess(NamedTuple):
    VERSION: Any
    absolute_file: Any
    bound: Any
    capsule_handoff: Any
    guarded_load: Any
    guarded_resolve: Any
    guarded_sha: Any
    prior_lifecycle_event: Any
    require: Any
    state: Any
    timestamp: Any


class AuthorIdentityRecoveryAccess(NamedTuple):
    absolute_file: Any
    bound: Any
    guarded_load: Any
    guarded_names: Any
    guarded_resolve: Any
    guarded_sha: Any
    require: Any
    state: Any




def repair_phase(contract_path, value, repo, request, events, expected_current_agent=None, *, access):
    """Validate recorded repair boundaries, not dispatch order or successful proof."""
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    guarded_load = access.guarded_load
    guarded_sha = access.guarded_sha
    history = access.history
    require = access.require
    state = access.state
    timestamp = access.timestamp
    identifier = request.get("repair_phase_id")
    require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", identifier)
            and identifier not in {".", ".."}, "Repair needs current request repair_phase_id")
    for included in value["repos"]:
        for _, _, event in history(Path(contract_path).parent / included, value):
            require(not (event.get("status") == "edited-unverified"
                         and event.get("repair_phase_id") == identifier), "Repair phase already used")
    previous_path, previous = events[-1][1:]
    implementations = [(path, event) for _, path, event in events if event.get("status") == "implemented"]
    require(implementations, "Repair needs original implementation state")
    original_path, original = implementations[0]
    agent = original.get("original_agent_id")
    state.text(agent, "original implementer agent ID")
    require(previous.get("original_agent_id") == agent, "Repair original implementer identity changed")
    # Without rotation the current author is the original; a capsule handoff moves the repair to a new author.
    current = expected_current_agent or previous.get("current_author_agent_id") or agent
    handoff = request.get("capsule_handoff")
    # The start is recorded before the spawn, so it names the predecessor and the capsule; only the end
    # names the new author. Without a handoff both events name the current author.
    start_agent = current
    end_agent = handoff["new_agent_id"] if handoff else current
    if "slice_id" in request:
        # Sliced runs: the fix goes to the author of that slice, whose identity was recorded on implementation.
        start_agent = end_agent = (original.get("slice_authors") or {}).get(request["slice_id"])
        state.text(start_agent, "slice author agent ID")
    directory = Path(contract_path).parent / "telemetry"
    paths = [directory / f"{identifier}-{suffix}.json" for suffix in ("start", "end")]
    start, end = [guarded_load(absolute_file(p, value), value) for p in paths]
    action = request["action"]
    expected = {"schema_version": VERSION, "run_id": value["run_id"], "workflow": value["workflow"],
                "repo": repo, "phase_id": identifier, "action": action,
                "phase": "gate-fix" if action == "gate-fix" else "review-fix",
                "previous_state_path": str(previous_path), "previous_state_sha256": guarded_sha(previous_path, value)}
    if handoff:
        expected["capsule_path"] = str(absolute_file(handoff["capsule_path"], value))
    counter = "attempt" if action == "gate-fix" else "round"
    expected[counter] = (previous.get("gate_fix_count", 0) + 1 if counter == "attempt"
                         else previous.get("latest_review_round", 0))
    for record, event, agent_id in ((start, "phase-start", start_agent), (end, "phase-end", end_agent)):
        binding = {**expected, "agent_id": agent_id}
        require(isinstance(record, dict) and all(record.get(k) == v for k, v in binding.items())
                and record.get("event") == event, "Repair phase binding mismatch")
    require(end.get("start_sha256") == guarded_sha(paths[0], value), "Repair phase start hash mismatch")
    require(timestamp(previous["at"]) <= timestamp(start.get("at")) <= timestamp(end.get("at"))
            <= datetime.now(timezone.utc), "Repair phase timestamp is stale, future or reversed")
    require(end.get("status") in {"passed", "failed", "blocked", "interrupted"},
            "Repair phase is not closed with an actual result status")
    prior_boundaries = start.get("prior_repair_boundaries", {})
    require(isinstance(prior_boundaries, dict), "Invalid prior repair boundary bindings")
    for path, expected_hash in prior_boundaries.items():
        boundary = absolute_file(path, value)
        require(boundary.parent == directory and guarded_sha(boundary, value) == expected_hash,
                "Prior repair boundary changed")
    operation_paths = access.agent_operation_seals(contract_path, value, end)
    return [str(p) for p in paths] + [str(previous_path), str(original_path), *prior_boundaries, *operation_paths]


def capsule_handoff(contract_path, value, repo, request, previous, events, current, fingerprint, slice_id=None, *, access):
    """Validate a fresh-author handoff from a run-local capsule; returns (sealed paths, new author)."""
    check_repair_capsule = access.check_repair_capsule
    require = access.require
    state = access.state
    handoff = request["capsule_handoff"]
    require(value.get("author_rotation") == "capsule", "Capsule handoff needs author_rotation: capsule")
    require(isinstance(handoff, dict) and set(handoff) == {"capsule_path", "new_agent_id"},
            "Capsule handoff needs capsule_path and new_agent_id")
    state.text(handoff["new_agent_id"], "new author agent ID")
    require(handoff["new_agent_id"] != current, "Handoff must change the author")
    paths = check_repair_capsule(contract_path, value, repo, handoff["capsule_path"], events, current, fingerprint, slice_id)
    return paths, handoff["new_agent_id"]


def check_repair_capsule(contract_path, value, repo, path, events, current, fingerprint, slice_id=None, *,
                         require_local_manifest=False, access):
    absolute_file = access.absolute_file
    bound = access.bound
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    require = access.require
    run_local_evidence_path = access.run_local_evidence_path
    state = access.state
    capsule_file = (run_local_evidence_path(path, Path(contract_path).parent, value, "Repair capsule")
                    if require_local_manifest else absolute_file(path, value))
    require(guarded_resolve(capsule_file, value).is_relative_to(guarded_resolve(Path(contract_path).parent, value)),
            "Capsule must be run-local")
    capsule = guarded_load(capsule_file, value)
    bound(value, repo, capsule)
    require(capsule.get("written_by") == current, "Capsule must be written by the current author")
    require(capsule.get("source_fingerprint") == fingerprint, "Capsule is stale for the recorded source")
    if slice_id is not None:
        require(capsule.get("slice_id") == slice_id, "Capsule belongs to another slice")
    require(not any(event.get("capsule_handoff", {}).get("capsule_path") == str(capsule_file)
                    for _, _, event in events), "Capsule already consumed by a handoff")
    for _, _, event in events:
        if not event.get("repo_repair_recovery_path"):
            continue
        recovery = guarded_load(absolute_file(event["repo_repair_recovery_path"], value), value)
        phase_id = recovery.get("phase_id")
        require(isinstance(phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id)
                and phase_id not in {".", ".."}, "Invalid recovered repair phase")
        start = guarded_load(Path(contract_path).parent / "telemetry" / f"{phase_id}-start.json", value)
        used = start.get("capsule_path")
        require(not used or guarded_resolve(used, value) != guarded_resolve(capsule_file, value),
                "Capsule already consumed by a partial repair handoff")
        if recovery.get("kind") == "ship-repo-partial-retry-continuation-v1":
            for artifact in recovery.get("artifact_hashes", {}):
                artifact_path = Path(artifact)
                if (guarded_resolve(artifact_path.parent, value)
                        != guarded_resolve(Path(contract_path).parent / "telemetry", value)
                        or not artifact_path.name.endswith("-start.json")):
                    continue
                boundary = guarded_load(artifact_path, value)
                used = boundary.get("capsule_path")
                require(not used or guarded_resolve(used, value) != guarded_resolve(capsule_file, value),
                        "Capsule already consumed by a partial repair handoff")
    if require_local_manifest:
        used_paths = (event.get("capsule_handoff", {}).get("capsule_path") for _, _, event in events)
        require(not any(isinstance(used, str) and guarded_resolve(Path(used).absolute(), value)
                        == guarded_resolve(capsule_file, value)
                        for used in used_paths), "Capsule already consumed by a handoff")
    manifest_file = (run_local_evidence_path(capsule["manifest_path"], Path(contract_path).parent, value,
                                             "Repair capsule manifest") if require_local_manifest
                     else absolute_file(capsule["manifest_path"], value))
    require(state.checked_manifest(manifest_file, loader=lambda path: guarded_load(path, value))["fingerprint"] == fingerprint,
            "Capsule manifest differs from the recorded source")
    return [str(capsule_file), str(manifest_file)]


def phase_binding_recovery(contract_path, value, repo, request, events, final, *, access):
    """Recover one malformed fresh-author phase pair without editing immutable telemetry."""
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    bound = access.bound
    capsule_handoff = access.capsule_handoff
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    prior_lifecycle_event = access.prior_lifecycle_event
    require = access.require
    state = access.state
    timestamp = access.timestamp
    path = absolute_file(request.get("phase_binding_recovery_path"), value)
    root = guarded_resolve(Path(contract_path).parent, value)
    require(guarded_resolve(path, value).is_relative_to(root), "Phase-binding recovery must be run-local")
    recovery = guarded_load(path, value)
    bound(value, repo, recovery)
    require(recovery.get("kind") == "ship-phase-binding-recovery-v1"
            and recovery.get("reason") == "fresh-author handoff capsule_path was omitted from immutable phase events"
            and isinstance(recovery.get("user_authorization"), str) and recovery["user_authorization"].strip(),
            "Invalid phase-binding recovery declaration")
    require(len(events) >= 3 and events[-1][2].get("status") == "blocked"
            and prior_lifecycle_event(events)[2].get("status") == "needs-fix", "Recovery requires blocked state after needs-fix")
    blocked_path, blocked = events[-1][1], events[-1][2]
    previous_path, previous = prior_lifecycle_event(events)[1:]
    require(recovery.get("blocked_state_path") == str(blocked_path)
            and recovery.get("blocked_state_sha256") == guarded_sha(blocked_path, value)
            and recovery.get("preceding_state_path") == str(previous_path)
            and recovery.get("preceding_state_sha256") == guarded_sha(previous_path, value),
            "Recovery state binding mismatch")
    identifier = recovery.get("phase_id")
    require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", identifier)
            and identifier not in {".", ".."} and recovery.get("capsule_path"),
            "Recovery must name the recorded repair phase and capsule")
    start_path = root / "telemetry" / f"{identifier}-start.json"
    end_path = root / "telemetry" / f"{identifier}-end.json"
    start, end = (guarded_load(absolute_file(path, value), value) for path in (start_path, end_path))
    action = "review-fix"
    expected = {"schema_version": VERSION, "run_id": value["run_id"], "workflow": value["workflow"],
                "repo": repo, "phase_id": identifier, "action": action, "phase": "review-fix",
                "previous_state_path": str(previous_path), "previous_state_sha256": guarded_sha(previous_path, value),
                "round": previous.get("latest_review_round", 0)}
    for record, event, agent in ((start, "phase-start", previous.get("current_author_agent_id")),
                                 (end, "phase-end", recovery.get("new_author_agent_id"))):
        require(isinstance(record, dict) and record.get("event") == event and record.get("agent_id") == agent
                and all(record.get(key) == val for key, val in expected.items()),
                "Recovery phase records differ from immutable observed boundaries")
    require(end.get("status") == "passed" and end.get("start_sha256") == guarded_sha(start_path, value),
            "Recovery requires a completed phase with matching start hash")
    require(timestamp(previous["at"]) <= timestamp(start["at"]) <= timestamp(end["at"])
            <= datetime.now(timezone.utc), "Recovery phase timestamps invalid")
    handoff = {"capsule_path": recovery["capsule_path"], "new_agent_id": recovery["new_author_agent_id"]}
    current = previous.get("current_author_agent_id") or previous.get("original_agent_id")
    capsule_paths, author = capsule_handoff(contract_path, value, repo, {"capsule_handoff": handoff},
                                            previous, events[:-1], current, previous["source_fingerprint"])
    require(author == end.get("agent_id") and final["fingerprint"] == blocked["source_fingerprint"],
            "Recovery source differs from the blocked repair source")
    require(blocked.get("review_path") == previous.get("review_path")
            and blocked.get("review_fingerprint") == previous.get("review_fingerprint"),
            "Blocked state changed review context")
    result_capsule_path = absolute_file(recovery.get("result_capsule_path"), value)
    result_capsule = guarded_load(result_capsule_path, value)
    bound(value, repo, result_capsule)
    require(result_capsule.get("written_by") == author
            and result_capsule.get("source_fingerprint") == final["fingerprint"],
            "Recovery result capsule does not bind the completed repair source")
    result_manifest = absolute_file(result_capsule.get("manifest_path"), value)
    require(state.checked_manifest(result_manifest, loader=lambda path: guarded_load(path, value))["fingerprint"]
            == final["fingerprint"],
            "Recovery result capsule manifest differs from repaired source")
    return [str(path), str(start_path), str(end_path), str(blocked_path), str(previous_path),
            *capsule_paths, str(result_capsule_path), str(result_manifest)], handoff


def author_identity_recovery(contract_path, value, repo, request, events, final, *, access):
    """Recover author identity from a sealed earlier capsule when lifecycle metadata lagged it."""
    absolute_file = access.absolute_file
    bound = access.bound
    guarded_load = access.guarded_load
    guarded_names = access.guarded_names
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    require = access.require
    state = access.state
    path = absolute_file(request.get("author_identity_recovery_path"), value)
    root = guarded_resolve(Path(contract_path).parent, value)
    require(guarded_resolve(path, value).is_relative_to(root), "Author-identity recovery must be run-local")
    recovery = guarded_load(path, value)
    bound(value, repo, recovery)
    require(recovery.get("kind") == "ship-author-identity-recovery-v1"
            and recovery.get("reason") == "prior capsule recovery did not advance current_author_agent_id"
            and isinstance(recovery.get("user_authorization"), str) and recovery["user_authorization"].strip(),
            "Invalid author-identity recovery declaration")
    require(events and events[-1][2].get("status") == "needs-fix", "Identity recovery requires needs-fix state")
    latest_path, latest = events[-1][1], events[-1][2]
    anchor_path = absolute_file(recovery.get("handoff_state_path"), value)
    require(guarded_resolve(anchor_path, value).is_relative_to(root), "Identity recovery anchor must be run-local")
    require(recovery.get("handoff_state_sha256") == guarded_sha(anchor_path, value), "Identity recovery anchor hash mismatch")
    anchor_matches = [(state_path, event) for _, state_path, event in events if state_path == anchor_path]
    require(len(anchor_matches) == 1 and anchor_matches[0][1].get("status") == "edited-unverified",
            "Identity recovery handoff state is not in history")
    anchor = anchor_matches[0][1]
    require(recovery.get("latest_state_path") == str(latest_path)
            and recovery.get("latest_state_sha256") == guarded_sha(latest_path, value), "Identity recovery latest state mismatch")
    capsule_handoff = anchor.get("capsule_handoff")
    require(isinstance(capsule_handoff, dict), "Identity recovery anchor has no capsule handoff")
    capsule_path = absolute_file(capsule_handoff.get("capsule_path"), value)
    require(str(capsule_path) == recovery.get("capsule_path"), "Identity recovery capsule mismatch")
    capsule = guarded_load(capsule_path, value)
    bound(value, repo, capsule)
    manifest_path = absolute_file(capsule.get("manifest_path"), value)
    require(capsule.get("written_by") == anchor.get("original_agent_id")
            and state.checked_manifest(manifest_path, loader=lambda path: guarded_load(path, value))["fingerprint"]
            == capsule.get("source_fingerprint"),
            "Identity recovery capsule does not prove its author/source binding")
    handoff_phase_id = recovery.get("handoff_phase_id")
    require(isinstance(handoff_phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", handoff_phase_id)
            and handoff_phase_id not in {".", ".."}, "Invalid identity recovery handoff phase ID")
    handoff_records = [guarded_load(root / "telemetry" / f"{handoff_phase_id}-{suffix}.json", value)
                       for suffix in ("start", "end")]
    handoff_previous_path = absolute_file(handoff_records[0].get("previous_state_path"), value)
    handoff_previous = next((event for _, event_path, event in events if event_path == handoff_previous_path), None)
    require(handoff_records[0].get("event") == "phase-start" and handoff_records[1].get("event") == "phase-end"
            and handoff_records[0].get("agent_id") == capsule.get("written_by")
            and handoff_records[1].get("agent_id") == capsule_handoff.get("new_agent_id")
            and handoff_previous is not None and handoff_previous.get("status") == "needs-fix"
            and capsule.get("source_fingerprint") == handoff_previous.get("source_fingerprint")
            and handoff_records[0].get("previous_state_sha256") == guarded_sha(handoff_previous_path, value)
            and handoff_records[1].get("previous_state_path") == str(handoff_previous_path)
            and handoff_records[1].get("previous_state_sha256") == guarded_sha(handoff_previous_path, value)
            and handoff_records[1].get("start_sha256") == guarded_sha(root / "telemetry" / f"{handoff_phase_id}-start.json", value)
            and handoff_records[1].get("status") == "passed", "Identity recovery handoff phase is invalid")
    author_capsule_path = absolute_file(recovery.get("author_capsule_path"), value)
    author_capsule = guarded_load(author_capsule_path, value)
    bound(value, repo, author_capsule)
    author_manifest = absolute_file(author_capsule.get("manifest_path"), value)
    require(author_capsule.get("written_by") == capsule_handoff.get("new_agent_id")
            and author_capsule.get("source_fingerprint") == anchor.get("source_fingerprint")
            and state.checked_manifest(author_manifest, loader=lambda path: guarded_load(path, value))["fingerprint"]
            == anchor.get("source_fingerprint"),
            "Identity recovery author capsule is invalid")
    result_capsule_path = absolute_file(recovery.get("result_capsule_path"), value)
    result_capsule = guarded_load(result_capsule_path, value)
    bound(value, repo, result_capsule)
    result_manifest = absolute_file(result_capsule.get("manifest_path"), value)
    require(result_capsule.get("written_by") == author_capsule.get("written_by")
            and result_capsule.get("source_fingerprint") == final["fingerprint"]
            and state.checked_manifest(result_manifest, loader=lambda path: guarded_load(path, value))["fingerprint"]
            == final["fingerprint"],
            "Identity recovery result capsule does not bind the repaired source")
    phase_id = recovery.get("phase_id")
    require(isinstance(phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id)
            and phase_id not in {".", ".."}, "Invalid identity recovery phase ID")
    phase_records = [guarded_load(root / "telemetry" / f"{phase_id}-{suffix}.json", value)
                     for suffix in ("start", "end")]
    require(all(record.get("phase_id") == phase_id and record.get("agent_id") == author_capsule.get("written_by")
                and record.get("previous_state_path") == str(latest_path)
                and record.get("previous_state_sha256") == guarded_sha(latest_path, value)
                and record.get("action") == "review-fix" and record.get("round") == latest.get("latest_review_round")
                for record in phase_records), "Identity recovery does not match the current repair phase")
    require(phase_records[0].get("event") == "phase-start" and phase_records[1].get("event") == "phase-end"
            and phase_records[1].get("start_sha256") == guarded_sha(root / "telemetry" / f"{phase_id}-start.json", value)
            and phase_records[1].get("status") == "passed", "Identity recovery repair phase is not complete")
    require(request.get("repair_phase_id") == phase_id,
            "Identity recovery must be tied to the edited-unverified repair phase")
    require(recovery.get("current_author_agent_id") == author_capsule.get("written_by")
            and recovery.get("current_author_agent_id") != latest.get("current_author_agent_id"),
            "Identity recovery author does not differ from stale metadata")
    return str(path), recovery["current_author_agent_id"], [str(path), str(anchor_path), str(capsule_path),
                                                             str(manifest_path),
                                                             str(root / "telemetry" / f"{handoff_phase_id}-start.json"),
                                                             str(root / "telemetry" / f"{handoff_phase_id}-end.json"),
                                                             str(author_capsule_path), str(author_manifest), str(result_capsule_path),
                                                             str(result_manifest), *(str(root / "telemetry" / name)
                                                             for name in guarded_names(root / "telemetry", value)
                                                             if name.startswith(phase_id) and name.endswith(".json"))]
