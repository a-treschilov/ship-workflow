"""Audit and account for gate-fix work across predecessor histories."""

from pathlib import Path
from typing import Any, Callable, NamedTuple


class LineageAccess(NamedTuple):
    read_policy: Callable[..., Any]
    guard_path: Callable[..., Any]
    guarded_resolve: Callable[..., Any]
    guarded_load: Callable[..., Any]
    with_read_policy: Callable[..., Any]
    pending_repo_recovery: Callable[..., Any]
    pending_slice_reservation_marker: Callable[..., Any]
    history: Callable[..., Any]
    validate_history: Callable[..., Any]
    require: Callable[..., Any]
    digest: Callable[..., Any]
    snapshot: Callable[..., Any]


class GateFixLineage:
    """Collect validated predecessor histories for one repository and one operation."""

    def __init__(self, value, repo, cache=None, *, access, limit, allow_invalid_telemetry=False):
        self.access = access
        self.limit = limit
        self.value = value
        self.repo = repo
        self.cache = {} if cache is None else cache
        self.allow_invalid_telemetry = allow_invalid_telemetry
        self.direct = {}
        self.runs = {}

    def cache_key(self, resolved):
        return resolved, self.repo, self.access.read_policy(self.value)

    def audit(self, path, visited, *, work_item=None, expected=None):
        access = self.access
        access.guard_path(path, self.value)
        resolved = access.guarded_resolve(path, self.value)
        access.require(
            resolved not in visited, "Historical budget reference cycle/current-run ancestry detected"
        )
        repo = self.repo
        root = self.value["repo_paths"][repo]
        inherited = access.read_policy(self.value)
        source = access.with_read_policy(access.guarded_load(path, {"_read_policy": inherited}), inherited)
        access.guard_path(path, source)
        events = access.history(Path(path).parent / repo, source)
        access.require(
            not access.pending_repo_recovery(
                path, source, repo, events, ignore_invalid=self.allow_invalid_telemetry
            ),
            "Historical repo has an unsettled partial repair reservation",
        )
        access.require(not access.pending_slice_reservation_marker(path, source, repo, events),
                       "Historical repo has an unsettled slice repair reservation")
        access.require(
            access.guard_path(source.get("repo_paths", {}).get(repo, ""), source).resolve()
            == access.guard_path(root, self.value).resolve(),
            "Gate-fix source repository mismatch",
        )
        work_item = work_item or self.value.get("budget_work_items", {}).get(repo)
        source_items = {
            entry.get("work_item")
            for entry in source.get("budget_continuity", [])
            if entry.get("repo") == repo and entry.get("slice_id") is None
        }
        source_item = source.get("budget_work_items", {}).get(repo)
        if source_item:
            source_items.add(source_item)
        access.require(
            not work_item or not source_items or source_items == {work_item},
            "Gate-fix source work item mismatch",
        )
        current_id = (self.value.get("workflow"), self.value.get("run_id"))
        source_id = (source["workflow"], source["run_id"])
        access.require(source_id != current_id, "Gate-fix source duplicates the current run")
        key = self.cache_key(resolved)
        if key not in self.cache:
            ancestors = {}
            verified_seals = {}
            snapshot = access.snapshot(path, repo, source)
            audited = access.validate_history(
                path,
                repo,
                visited,
                inherited_policy=inherited,
                lineage_cache=self.cache,
                lineage_out=ancestors,
                verified_out=verified_seals,
            )
            access.require(
                snapshot == access.snapshot(path, repo, source), "Gate-fix source changed during audit"
            )
            source = {**source, "_audited_seals": verified_seals, "_audited_contract_path": str(path)}
            self.cache[key] = audited, ancestors, snapshot, source
        audited, ancestors, _, _ = self.cache[key]
        events = access.history(Path(path).parent / repo, source)
        access.require(
            not access.pending_repo_recovery(
                path, source, repo, events, ignore_invalid=self.allow_invalid_telemetry
            ),
            "Historical repo has an unsettled partial repair reservation",
        )
        access.require(not access.pending_slice_reservation_marker(path, source, repo, events),
                       "Historical repo has an unsettled slice repair reservation")
        access.require(
            not any(snapshot[0] in visited for snapshot in ancestors.values()),
            "Historical budget reference cycle/current-run ancestry detected",
        )
        access.require(current_id not in ancestors, "Gate-fix ancestry duplicates the current run")
        access.guard_path(audited["state_path"], source)
        history_hash = audited["history_sha256"]
        if expected is not None:
            access.require(history_hash == expected, "Gate-fix source history SHA-256 mismatch")
        access.require(
            self.direct.setdefault(str(resolved), history_hash) == history_hash,
            "Conflicting gate-fix source snapshots",
        )
        snapshot = (
            resolved,
            history_hash,
            audited["gate_fix_budget"]["current_used_attempts"],
            frozenset(source_items),
        )
        for identity, record in [*ancestors.items(), (source_id, snapshot)]:
            _, _, _, recorded_items = record
            access.require(
                not work_item or not recorded_items or recorded_items == {work_item},
                "Gate-fix source work item mismatch",
            )
            access.require(
                self.runs.setdefault(identity, record) == record,
                "Duplicate or conflicting gate-fix run import",
            )
        return audited

    def summary(self, current):
        historical = sum(snapshot[2] for snapshot in self.runs.values())
        return {
            "limit": self.limit,
            "historical_used_attempts": historical,
            "current_used_attempts": current,
            "cumulative_used_attempts": historical + current,
            "remaining_attempts": max(0, self.limit - historical - current),
        }

    def source_hash(self):
        return self.access.digest(sorted(self.direct.items()))

    def history_hash(self, contract_hash, states):
        return self.access.digest(
            {"contract_sha256": contract_hash, "states": states, "sources": sorted(self.direct.items())}
        )
