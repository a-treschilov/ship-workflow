"""Discover and audit locally related runs and replacement lineages."""

import json
from pathlib import Path
import stat
from typing import Any, Callable, NamedTuple


class RelatedRunAccess(NamedTuple):
    history: Callable[..., Any]
    audit_slice_history: Callable[..., Any]
    budget_continuity: Callable[..., Any]
    checked_slice_schedule: Callable[..., Any]
    history_seal: Callable[..., Any]
    guarded_entries: Callable[..., Any]
    guarded_history: Callable[..., Any]
    guarded_load: Callable[..., Any]
    guarded_names: Callable[..., Any]
    guarded_sha: Callable[..., Any]
    replacement_chain: Callable[..., Any]
    reserve_predecessors: Callable[..., Any]
    validate_history: Callable[..., Any]
    review_budget: Callable[..., Any]
    lineage_factory: Callable[..., Any]


class RelatedRunAudit:
    """Reconcile related repositories and slices with approved continuity."""

    def __init__(self, state, artifacts, access):
        self.state = state
        self.artifacts = artifacts
        self.access = access

    def check_related_budgets(
        self, value, repo, contract_path, *, excluded_related_runs=(), related_inputs=None, lineage_cache=None
    ):
        """Fail closed when a locally identified related run has not been carried forward."""
        work_item = value.get("budget_work_items", {}).get(repo)
        if not work_item:
            work_item = next(
                (
                    item.get("work_item")
                    for item in value.get("budget_continuity", [])
                    if item.get("repo") == repo and item.get("slice_id") is None
                ),
                None,
            )
        if not work_item:
            return
        root = Path(contract_path).parent.parent.parent
        current = self.artifacts.guarded_resolve(contract_path, value)
        lineage = self.access.lineage_factory(value, repo, lineage_cache)
        events = self.access.history(Path(contract_path).parent / repo, value)
        if any(event.get("budget_grant_applied") for _, _, event in events):
            self.access.validate_history(
                contract_path, repo, lineage_cache=lineage.cache, lineage_out=lineage.runs
            )
        else:
            self.access.budget_continuity(value, repo, contract_path, gate_lineage=lineage)
        inherited_policies = tuple(policy for (_, _, policies) in lineage.cache for policy in policies)
        value = self.artifacts.with_read_policy(value, inherited_policies)
        covered = {snapshot[0] for snapshot in lineage.runs.values()}
        replacement_records = list(value.get("_setup_replacements", []))
        has_replacement = bool(replacement_records)
        for replacement in replacement_records:
            path = self.artifacts.absolute_file(replacement["contract_path"], value)
            ancestor = self.artifacts.with_read_policy(
                self.access.guarded_load(path, value), self.artifacts.read_policy(value)
            )
            value = self.artifacts.with_read_policy(value, self.artifacts.read_policy(ancestor))
        covered.update(
            self.artifacts.guarded_resolve(item["contract_path"], value) for item in replacement_records
        )
        for source in list(covered):
            if source in {
                self.artifacts.guarded_resolve(item["contract_path"], value)
                for item in value.get("_setup_replacements", [])
            }:
                continue
            ancestor = self.artifacts.with_read_policy(
                self.access.guarded_load(self.artifacts.absolute_file(source, value), value),
                self.artifacts.read_policy(value),
            )
            replacements = self.access.replacement_chain(ancestor, source)
            value = self.artifacts.with_read_policy(value, self.artifacts.read_policy(ancestor))
            for replacement in replacements:
                path = self.artifacts.absolute_file(replacement["contract_path"], value)
                replaced = self.artifacts.with_read_policy(
                    self.access.guarded_load(path, value), self.artifacts.read_policy(value)
                )
                value = self.artifacts.with_read_policy(value, self.artifacts.read_policy(replaced))
            replacement_records.extend(replacements)
            has_replacement = has_replacement or bool(replacements)
            covered.update(
                self.artifacts.guarded_resolve(item["contract_path"], value) for item in replacements
            )
        for item in value.get("budget_continuity", []):
            if item.get("repo") != repo or item.get("slice_id") is None:
                continue
            current_slice = item
            inherited = self.artifacts.read_policy(value)
            visited = set()
            while current_slice:
                source = self.artifacts.absolute_file(
                    current_slice.get("source_contract_path"), {"_read_policy": inherited}
                )
                source_key = (
                    self.artifacts.guarded_resolve(source, {"_read_policy": inherited}),
                    current_slice.get("source_slice_id"),
                )
                self.state.require(source_key not in visited, "Historical slice reference cycle")
                visited.add(source_key)
                ancestor = self.artifacts.with_read_policy(
                    self.access.guarded_load(source, {"_read_policy": inherited}), inherited
                )
                inherited = self.artifacts.read_policy(ancestor)
                value = self.artifacts.with_read_policy(value, inherited)
                replacements = self.access.replacement_chain(ancestor, source)
                replacement_records.extend(replacements)
                has_replacement = has_replacement or bool(replacements)
                covered.update(
                    self.artifacts.guarded_resolve(record["contract_path"], value) for record in replacements
                )
                slice_id = current_slice.get("source_slice_id")
                current_slice = next(
                    (
                        entry
                        for entry in ancestor.get("budget_continuity", [])
                        if entry.get("repo") == repo and entry.get("slice_id") == slice_id
                    ),
                    None,
                )
        if has_replacement:
            for item in value.get("budget_continuity", []):
                if item.get("repo") != repo or item.get("slice_id") is None:
                    continue
                self.state.require(
                    self.access.history_seal(item, "source_history_sha256"),
                    "Replacement slice requires a history SHA-256",
                )
                self.access.budget_continuity(value, repo, contract_path, item["slice_id"])
                source_item = item
                while source_item:
                    source = self.artifacts.absolute_file(source_item.get("source_contract_path"), value)
                    old = self.artifacts.with_read_policy(
                        self.access.guarded_load(source, value), self.artifacts.read_policy(value)
                    )
                    value = self.artifacts.with_read_policy(value, self.artifacts.read_policy(old))
                    if not self.access.guarded_history(source.parent / repo, old):
                        telemetry = source.parent / "telemetry"
                        for name in self.access.guarded_names(telemetry, old):
                            if not name.endswith(".json"):
                                continue
                            event_path = telemetry / name
                            policies = self.artifacts.read_policy(old)
                            guarded = self.state.guard_excluded_paths(
                                event_path.absolute(), policies, pinned=bool(policies)
                            )
                            if not policies:
                                guarded = guarded.resolve()
                            with self.state.capture_open(guarded) as handle:
                                event = json.load(handle)
                            self.state.require(
                                not (
                                    event.get("repo") in {None, repo}
                                    and event.get("slice_id") is None
                                    and event.get("phase") in {"review-fix", "gate-fix"}
                                ),
                                "Repo repair telemetry exists without repository history",
                            )
                        covered.add(self.artifacts.guarded_resolve(source, value))
                    old_slice = source_item.get("source_slice_id")
                    prior = [
                        entry
                        for entry in old.get("budget_continuity", [])
                        if entry.get("repo") == repo and entry.get("slice_id") == old_slice
                    ]
                    self.state.require(len(prior) <= 1, "Duplicate prior slice continuity")
                    source_item = prior[0] if prior else None
        related_paths = []
        for run_group in (root / ".ship-runs", root / ".fix-runs"):
            for name in self.access.guarded_names(run_group, value, skip_names=excluded_related_runs):
                directory = run_group / name
                try:
                    names = self.access.guarded_names(directory, value)
                except NotADirectoryError:
                    continue
                candidate = directory / "contract.json"
                self.artifacts.guard_path(candidate, value)
                if "contract.json" not in names:
                    if related_inputs is not None:
                        related_inputs[str(candidate)] = None
                    continue
                if self.artifacts.guarded_resolve(candidate, value) == current:
                    continue
                candidate_hash = (
                    self.access.guarded_sha(candidate, value) if related_inputs is not None else None
                )
                other = self.access.guarded_load(candidate, value)
                if related_inputs is not None:
                    self.state.require(
                        self.access.guarded_sha(candidate, value) == candidate_hash,
                        f"Related contract changed during inspection: {candidate}",
                    )
                    related_inputs[str(candidate)] = candidate_hash
                other_work = dict(other.get("budget_work_items", {}))
                for item in other.get("budget_continuity", []):
                    if item.get("slice_id") is None:
                        other_work.setdefault(item["repo"], item["work_item"])
                related = any(
                    identifier == work_item
                    and self.artifacts.guarded_resolve(other.get("repo_paths", {}).get(name, ""), value)
                    == self.artifacts.guarded_resolve(value["repo_paths"][repo], value)
                    for name, identifier in other_work.items()
                )
                if related:
                    self.state.require(
                        self.artifacts.guarded_resolve(candidate, value) in covered,
                        f"Related run is missing from budget continuity: {candidate}",
                    )
                    related_paths.append(candidate)
        if has_replacement:
            related_paths.extend(path for path in covered if path != current)
            carried = []
            for replacement in replacement_records:
                old_path = self.artifacts.absolute_file(replacement["contract_path"], value)
                old = self.artifacts.with_read_policy(
                    self.access.guarded_load(old_path, value), self.artifacts.read_policy(value)
                )
                declarations = old.get("budget_continuity", [])
                self.state.require(isinstance(declarations, list), "Invalid replaced setup continuity")
                for entry in declarations:
                    self.state.require(isinstance(entry, dict), "Invalid replaced setup continuity entry")
                    if entry.get("repo") == repo:
                        old_lineage = (
                            self.access.lineage_factory(old, repo, lineage.cache)
                            if entry.get("slice_id") is None
                            else None
                        )
                        self.access.budget_continuity(
                            old, repo, old_path, entry.get("slice_id"), gate_lineage=old_lineage
                        )
                        carried.append((old, entry))
            slices = self.check_replacement_slice_coverage(
                value, repo, contract_path, related_paths, carried, lineage_cache=lineage.cache
            )
            repo_sources = {snapshot[0] for snapshot in lineage.runs.values()}
            for old, entry in carried:
                self.state.require(
                    entry.get("work_item") == work_item, "Replaced setup continuity work item mismatch"
                )
                if "recovery_sources" in entry:
                    sources = entry["recovery_sources"]
                    self.state.require(
                        isinstance(sources, list) and sources, "Invalid replaced setup recovery sources"
                    )
                    references = [
                        (source.get("contract_path"), source.get("contract_sha256")) for source in sources
                    ]
                else:
                    references = [(entry.get("source_contract_path"), entry.get("source_contract_sha256"))]
                for raw, expected in references:
                    source = self.artifacts.absolute_file(raw, old)
                    self.state.require(
                        self.access.guarded_sha(source, old) == expected,
                        "Replaced setup predecessor contract seal mismatch",
                    )
                    identity = self.artifacts.guarded_resolve(source, old)
                    if entry.get("slice_id") is None:
                        self.state.require(
                            identity in repo_sources,
                            "Replaced setup predecessor is missing from budget continuity",
                        )
                        successor = self.access.budget_continuity(
                            value, repo, contract_path, gate_lineage=lineage
                        )
                    else:
                        self.state.require(
                            (identity, entry.get("source_slice_id")) in slices,
                            "Replaced setup slice predecessor is missing from budget continuity",
                        )
                        successor = slices[(identity, entry.get("source_slice_id"))]
                    self.state.require(
                        successor is not None
                        and successor["used_passes"] >= entry["used_passes"]
                        and successor["effective_limit"] >= entry["effective_limit"],
                        "Replacement cannot reduce carried budget usage or allowance",
                    )
            if value.get("setup_replacement") is not None and not value.get("_pending_replacement"):
                pending = self.access.reserve_predecessors(
                    value,
                    Path(contract_path),
                    self.access.guarded_sha(contract_path, value),
                    value,
                    lineage_cache=lineage.cache,
                )
                self.state.require(not pending, "Predecessor reservation is missing")

    def check_replacement_slice_coverage(
        self, value, repo, contract_path, related_paths, carried, *, lineage_cache=None
    ):
        """Require every related started slice to appear in a validated continuity chain."""
        covered = {}
        approved_slices = None
        for item in value.get("budget_continuity", []):
            if item.get("repo") != repo or item.get("slice_id") is None:
                continue
            self.state.require(
                item.get("work_item") == value.get("budget_work_items", {}).get(repo),
                "Replacement slice work item mismatch",
            )
            self.state.require(
                self.access.history_seal(item, "source_history_sha256"),
                "Replacement slice requires a history SHA-256",
            )
            self.access.budget_continuity(value, repo, contract_path, item["slice_id"])
            if approved_slices is None:
                schedule = value.get("slice_schedules", {}).get(repo)
                self.state.require(
                    isinstance(schedule, dict), "Replacement slice requires an approved schedule"
                )
                approved, _ = self.access.checked_slice_schedule(
                    value, repo, schedule.get("path"), lineage_cache=lineage_cache
                )
                approved_slices = {entry["id"] for entry in approved["slices"]}
            self.state.require(item["slice_id"] in approved_slices, "Unknown slice")
            source = self.artifacts.absolute_file(item["source_contract_path"], value)
            ancestor = self.artifacts.with_read_policy(
                self.access.guarded_load(source, value), self.artifacts.read_policy(value)
            )
            self.state.require(
                self.artifacts.guarded_resolve(ancestor.get("repo_paths", {}).get(repo, ""), ancestor)
                == self.artifacts.guarded_resolve(value["repo_paths"][repo], ancestor),
                "Slice continuity repository mismatch",
            )
            audited = self.access.audit_slice_history(
                source,
                repo,
                item["source_slice_id"],
                inherited_policy=self.artifacts.read_policy(value),
                strict=True,
            )
            direct_totals = (
                item["used_passes"] == audited["historical_used_passes"] + audited["review_fix_count"]
                and item["effective_limit"] == audited["historical_used_passes"] + audited["review_fix_limit"]
            )
            fields = (
                "source_contract_sha256",
                "source_state_sha256",
                "used_passes",
                "effective_limit",
                "approved_by",
                "user_authorization",
                "reason",
                "approved_at",
                "decision_path",
                "decision_sha256",
            )
            carried_totals = any(
                previous.get("slice_id") is not None
                and self.artifacts.guarded_resolve(previous.get("source_contract_path", ""), value)
                == self.artifacts.guarded_resolve(source, value)
                and previous.get("source_slice_id") == item["source_slice_id"]
                and all(previous.get(key) == item.get(key) for key in fields)
                for _, previous in carried
            )
            self.state.require(
                direct_totals or carried_totals, "Slice continuity totals differ from audited history"
            )
            current = item
            inherited = self.artifacts.read_policy(value)
            while current:
                source = self.artifacts.absolute_file(
                    current.get("source_contract_path"), {"_read_policy": inherited}
                )
                slice_id = self.state.relative_path(current.get("source_slice_id"))
                key = (self.artifacts.guarded_resolve(source, {"_read_policy": inherited}), slice_id)
                self.state.require(key not in covered, "Duplicate or cyclic slice history import")
                covered[key] = item
                ancestor = self.artifacts.with_read_policy(
                    self.access.guarded_load(source, {"_read_policy": inherited}), inherited
                )
                inherited = self.artifacts.read_policy(ancestor)
                prior = [
                    entry
                    for entry in ancestor.get("budget_continuity", [])
                    if entry.get("repo") == repo and entry.get("slice_id") == slice_id
                ]
                self.state.require(len(prior) <= 1, "Duplicate prior slice continuity")
                self.state.require(
                    not prior or prior[0].get("work_item") == item["work_item"],
                    "Slice ancestor work item mismatch",
                )
                current = prior[0] if prior else None
        for source in related_paths:
            slices = source.parent / repo / "slices"
            for name, mode in self.access.guarded_entries(slices, value):
                directory = slices / name
                self.artifacts.guard_path(directory, value)
                self.state.require(not stat.S_ISLNK(mode), "Slice history directory cannot be a symlink")
                if not stat.S_ISDIR(mode):
                    continue
                events = self.access.guarded_history(directory, value)
                if events:
                    self.state.require(
                        (self.artifacts.guarded_resolve(source, value), directory.name) in covered,
                        f"Related slice history is missing from budget continuity: {directory}",
                    )
        return covered

    def collect_setup_replacements(self, value, contract_path, repo, *, lineage=None, lineage_cache=None):
        """Collect replacement links from this contract and audited predecessor contracts."""
        if lineage is None:
            lineage = self.access.lineage_factory(value, repo, lineage_cache)
            events = self.access.history(Path(contract_path).parent / repo, value)
            self.access.review_budget(events, contract_path, value, repo, gate_lineage=lineage)
        records = list(self.access.replacement_chain(value, contract_path))
        seen = {item["closure_path"]: item for item in records}
        sources = {}
        for (source, cached_repo, policy), _ in lineage.cache.items():
            if cached_repo == repo:
                sources.setdefault(source, []).extend(policy)
        for item in value.get("budget_continuity", []):
            if item.get("repo") != repo or item.get("slice_id") is None:
                continue
            current = item
            visited = set()
            inherited = self.artifacts.read_policy(value)
            while current:
                source = self.artifacts.absolute_file(
                    current.get("source_contract_path"), {"_read_policy": inherited}
                )
                key = (
                    self.artifacts.guarded_resolve(source, {"_read_policy": inherited}),
                    current.get("source_slice_id"),
                )
                self.state.require(key not in visited, "Historical slice reference cycle")
                visited.add(key)
                old = self.artifacts.with_read_policy(
                    self.access.guarded_load(source, {"_read_policy": inherited}), inherited
                )
                inherited = self.artifacts.read_policy(old)
                sources.setdefault(
                    self.artifacts.guarded_resolve(source, {"_read_policy": inherited}), []
                ).extend(inherited)
                source_slice = current.get("source_slice_id")
                current = next(
                    (
                        entry
                        for entry in old.get("budget_continuity", [])
                        if entry.get("repo") == repo and entry.get("slice_id") == source_slice
                    ),
                    None,
                )
        for source, inherited in sorted(sources.items()):
            inherited = tuple(inherited)
            old = self.artifacts.with_read_policy(
                self.access.guarded_load(
                    self.artifacts.absolute_file(source, {"_read_policy": inherited}),
                    {"_read_policy": inherited},
                ),
                inherited,
            )
            for item in self.access.replacement_chain(old, source):
                previous = seen.setdefault(item["closure_path"], item)
                self.state.require(previous == item, "Conflicting setup replacement snapshots")
                if item not in records:
                    records.append(item)
        return records

    def all_setup_replacements(self, value, contract_path, *, lineage_cache=None):
        if lineage_cache is None:
            lineage_cache = {}
        records, seen = [], {}
        for repo in value["repos"]:
            for item in self.collect_setup_replacements(
                value, contract_path, repo, lineage_cache=lineage_cache
            ):
                previous = seen.setdefault(item["closure_path"], item)
                self.state.require(previous == item, "Conflicting setup replacement snapshots")
                if item not in records:
                    records.append(item)
        return records
