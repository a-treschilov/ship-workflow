"""Inspect immutable repository repair reservations and their phase status."""

import json
from pathlib import Path
from typing import Any, Callable, NamedTuple


class RecoveryReservationAccess(NamedTuple):
    guarded_load: Callable[..., Any]
    guarded_names: Callable[..., Any]
    guarded_resolve: Callable[..., Any]
    guarded_sha: Callable[..., Any]
    require: Callable[..., Any]
    run_local_evidence_path: Callable[..., Any]
    guarded_exists: Callable[..., Any]


def pending_repo_recovery(contract_path, value, repo, events, *, ignore_invalid=False, access):
    """Find an uncharged retry reservation in immutable phase starts."""
    guarded_load = access.guarded_load
    guarded_names = access.guarded_names
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    require = access.require
    run_local_evidence_path = access.run_local_evidence_path
    directory = Path(contract_path).parent / "telemetry"
    consumed = {
        event.get("repair_phase_id")
        for _, _, event in events
        if event.get("repo_repair_recovery_path") and event.get("status") == "edited-unverified"
    }
    starts = {}
    parents = {}
    names = guarded_names(directory, value)
    known_names = set(names)
    if events and events[-1][2].get("status") == "blocked":
        latest_path = events[-1][1]
        for name in names:
            if not name.endswith("-end.json") or name.replace("-end.json", "-start.json") in known_names:
                continue
            try:
                end = guarded_load(directory / name, value)
            except json.JSONDecodeError:
                if ignore_invalid:
                    continue
                raise
            if (
                end.get("repo") == repo
                and end.get("slice_id") is None
                and end.get("phase") == "review-fix"
                and end.get("action") == "review-fix"
                and end.get("previous_state_sha256") == guarded_sha(latest_path, value)
                and guarded_resolve(end.get("previous_state_path"), value)
                == guarded_resolve(latest_path, value)
            ):
                raise ValueError(f"Retry phase start is missing: {name}")
    for name in names:
        if not name.endswith("-start.json"):
            continue
        path = directory / name
        try:
            start = guarded_load(path, value)
        except json.JSONDecodeError:
            if ignore_invalid:
                continue
            raise
        if start.get("repo") == repo and start.get("slice_id") is None and start.get("repair_recovery_path"):
            recovery_path = run_local_evidence_path(
                start["repair_recovery_path"],
                Path(contract_path).parent,
                value,
                "Repo partial repair recovery",
            )
            require(
                guarded_sha(recovery_path, value) == start.get("repair_recovery_sha256"),
                "Reserved partial recovery changed",
            )
            recovery = guarded_load(recovery_path, value)
            kind = recovery.get("kind")
            if kind not in {
                "ship-repo-partial-repair-recovery-v1",
                "ship-repo-partial-retry-continuation-v1",
            }:
                continue
            identifier = start.get("phase_id")
            require(
                isinstance(identifier, str)
                and name == f"{identifier}-start.json"
                and identifier not in starts,
                "Invalid reserved retry phase ID",
            )
            require(recovery.get("retry_phase_id") == identifier, "Reserved retry declaration ID mismatch")
            starts[identifier] = (path, start)
            if kind == "ship-repo-partial-retry-continuation-v1":
                parents[identifier] = recovery.get("failed_phase_id")
    for identifier, parent in parents.items():
        require(parent in starts and parent != identifier, "Reserved retry predecessor is missing")
    for identifier in list(consumed):
        seen = set()
        while identifier in parents:
            require(identifier not in seen, "Reserved retry chain contains a cycle")
            seen.add(identifier)
            identifier = parents[identifier]
            consumed.add(identifier)
    remaining = set(starts) - consumed
    children = {}
    for identifier in remaining:
        parent = parents.get(identifier)
        if parent is not None:
            require(parent in remaining, "Reserved retry predecessor is already consumed")
            children.setdefault(parent, []).append(identifier)
    require(all(len(items) == 1 for items in children.values()), "Competing reserved retry continuations")
    roots = remaining - set(parents)
    require(len(roots) <= 1, "Multiple pending repo partial repair reservations")
    if not remaining:
        return None
    require(roots, "Reserved retry chain contains a cycle")
    current = next(iter(roots))
    visited = set()
    while current in children:
        require(current not in visited, "Reserved retry chain contains a cycle")
        visited.add(current)
        current = children[current][0]
    visited.add(current)
    require(visited == remaining, "Disconnected reserved retry chain")
    return starts[current]


def repo_recovery_reservation_status(contract_path, value, reservation, *, access):
    """Describe a reservation without treating a phase end as repair proof."""
    guarded_exists = access.guarded_exists
    guarded_load = access.guarded_load
    guarded_sha = access.guarded_sha
    require = access.require
    start_path, start = reservation
    end_path = Path(contract_path).parent / "telemetry" / f"{start['phase_id']}-end.json"
    result = {"reserved_passes": 1, "reserved_phase_id": start["phase_id"], "reserved_phase_status": "open"}
    if guarded_exists(end_path, value):
        end = guarded_load(end_path, value)
        require(
            end.get("event") == "phase-end"
            and end.get("start_sha256") == guarded_sha(start_path, value)
            and all(
                end.get(key) == start.get(key)
                for key in ("run_id", "workflow", "repo", "phase_id", "phase", "session_id", "slice_id")
            )
            and end.get("status") in {"passed", "failed", "blocked", "interrupted"},
            "Invalid reserved retry phase end",
        )
        result["reserved_phase_status"] = end["status"]
    return result
