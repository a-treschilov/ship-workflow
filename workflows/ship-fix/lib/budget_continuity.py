"""Validate explicitly approved budget continuity across immutable histories."""

import re
from pathlib import Path
from typing import Any, Callable, NamedTuple


class ContinuityAccess(NamedTuple):
    guarded_load: Callable[..., Any]
    guarded_sha: Callable[..., Any]
    history: Callable[..., Any]
    audit_slice_history: Callable[..., Any]
    pending_repo_recovery: Callable[..., Any]
    pending_slice_reservation_marker: Callable[..., Any]
    validate_history: Callable[..., Any]
    timestamp: Callable[..., Any]
    lineage_factory: Callable[..., Any]


class BudgetContinuity:
    """Audit inherited budgets without resetting or rewriting predecessor history."""

    def __init__(self, state, artifacts, access, standard_limit):
        self.state = state
        self.artifacts = artifacts
        self.access = access
        self.standard_limit = standard_limit

    def continuity_history_seals(self, item):
        if "recovery_sources" in item:
            sources = item["recovery_sources"]
            self.state.require(
                isinstance(sources, list) and sources and all(isinstance(source, dict) for source in sources),
                "Budget recovery requires source histories",
            )
            seals = [self.history_seal(source, "history_sha256") for source in sources]
            self.state.require(
                not any(seals) or all(seals), "Budget recovery has incomplete source history seals"
            )
            return seals
        return [self.history_seal(item, "source_history_sha256")]

    def budget_continuity(
        self,
        value,
        repo,
        contract_path,
        slice_id=None,
        *,
        visited_contracts=(),
        gate_lineage=None,
        slice_cache=None,
    ):
        """Validate an explicitly approved carryover without changing historical counters."""
        entries = value.get("budget_continuity", [])
        self.state.require(isinstance(entries, list), "Invalid budget continuity")
        keys = [(item.get("repo"), item.get("slice_id")) for item in entries if isinstance(item, dict)]
        self.state.require(
            len(keys) == len(entries) and len(set(keys)) == len(keys), "Duplicate budget continuity scope"
        )
        matches = [item for item in entries if item.get("repo") == repo and item.get("slice_id") == slice_id]
        if not matches:
            return None
        item = matches[0]
        visited = set(visited_contracts) | {self.artifacts.guarded_resolve(contract_path, value)}
        if "recovery_sources" in item:
            return self.recovery_continuity(value, repo, item, slice_id, visited, gate_lineage)
        self.state.require(item.get("approved_by") == "user", "Budget continuity requires user approval")
        for key in ("work_item", "user_authorization", "reason"):
            self.state.text(item.get(key), key)
        self.access.timestamp(item.get("approved_at"))
        used, limit = item.get("used_passes"), item.get("effective_limit")
        self.state.require(
            type(used) is int and type(limit) is int and 0 <= used <= limit,
            "Invalid continuity usage or limit",
        )
        source = self.artifacts.absolute_file(item.get("source_contract_path"), value)
        self.state.require(
            self.artifacts.guarded_resolve(source, value) not in visited,
            "Budget continuity cycle/current run reference",
        )
        self.state.require(
            self.access.guarded_sha(source, value) == item.get("source_contract_sha256"),
            "Continuity contract seal mismatch",
        )
        old = self.access.guarded_load(source, value)
        self.state.require(
            old.get("workflow") == value["workflow"]
            and repo in old.get("repos", [])
            and source.parent.name == old.get("run_id"),
            "Continuity source run mismatch",
        )
        old = self.artifacts.with_read_policy(old, self.artifacts.read_policy(value))
        self.artifacts.guard_path(source, old)
        source_slice = item.get("source_slice_id")
        self.state.require((slice_id is None) == (source_slice is None), "Continuity scope kind mismatch")
        if source_slice is not None:
            self.state.relative_path(source_slice)
        directory = source.parent / repo
        if source_slice is not None:
            directory = directory / "slices" / source_slice
        events = self.access.history(directory, old)
        self.state.require(events, "Continuity source history missing")
        source_state = self.artifacts.absolute_file(item.get("source_state_path"), old)
        self.state.require(
            self.artifacts.guarded_resolve(source_state, old)
            == self.artifacts.guarded_resolve(events[-1][1], old)
            and self.access.guarded_sha(source_state, old) == item.get("source_state_sha256"),
            "Continuity state seal mismatch",
        )
        decision = self.artifacts.absolute_file(item.get("decision_path"), value)
        self.state.require(
            self.access.guarded_sha(decision, value) == item.get("decision_sha256"),
            "Continuity decision seal mismatch",
        )
        self.state.require(
            used >= events[-1][2].get("review_fix_count", 0), "Continuity cannot reduce recorded usage"
        )
        if source_slice is None:
            prior = [
                entry
                for entry in old.get("budget_continuity", [])
                if entry.get("repo") == repo and entry.get("slice_id") is None
            ]
            self.state.require(len(prior) <= 1, "Duplicate prior continuity")
            if prior:
                self.state.require(
                    prior[0].get("work_item") == item["work_item"], "Continuity work item mismatch"
                )
                self.state.require(
                    used >= prior[0]["used_passes"] + events[-1][2].get("review_fix_count", 0),
                    "Continuity cannot reduce cumulative usage",
                )
            lineage = gate_lineage if gate_lineage is not None else self.access.lineage_factory(value, repo)
            audited = lineage.audit(
                source,
                visited,
                work_item=item["work_item"],
                expected=self.history_seal(item, "source_history_sha256"),
            )
            self.state.require(
                self.artifacts.guarded_resolve(audited["state_path"], old)
                == self.artifacts.guarded_resolve(source_state, old)
                and audited["state_sha256"] == item["source_state_sha256"],
                "Continuity state seal mismatch",
            )
            return item
        audited = self.access.audit_slice_history(
            source,
            repo,
            source_slice,
            inherited_policy=self.artifacts.read_policy(value),
            visited_contracts=visited,
            cache=slice_cache,
        )
        expected = self.history_seal(item, "source_history_sha256")
        self.state.require(
            expected is None or expected == audited["history_sha256"], "Slice history SHA-256 mismatch"
        )
        if expected is not None:
            self.state.require(
                self.artifacts.guarded_resolve(old.get("repo_paths", {}).get(repo, ""), old)
                == self.artifacts.guarded_resolve(value.get("repo_paths", {}).get(repo, ""), old),
                "Slice continuity repository mismatch",
            )
            old_item = old.get("budget_work_items", {}).get(repo)
            self.state.require(not old_item or old_item == item["work_item"], "Continuity work item mismatch")
        prior = next(
            (
                entry
                for entry in old.get("budget_continuity", [])
                if entry.get("repo") == repo and entry.get("slice_id") == source_slice
            ),
            None,
        )
        if prior:
            self.state.require(prior["work_item"] == item["work_item"], "Continuity work item mismatch")
            self.state.require(
                used >= prior["used_passes"] + audited["review_fix_count"],
                "Continuity cannot reduce cumulative usage",
            )
        return item

    def history_seal(self, source, key):
        if key not in source:
            return None
        digest = source[key]
        self.state.require(
            isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest),
            "Invalid gate-fix source history SHA-256",
        )
        return digest

    def recovery_continuity(self, value, repo, item, slice_id, visited, gate_lineage):
        """Reconcile independent, audited repo histories without rewriting their events."""
        self.state.require(slice_id is None, "Budget recovery supports repository histories only")
        self.state.require(item.get("approved_by") == "user", "Budget recovery requires user approval")
        for key in ("work_item", "user_authorization", "approval_question", "reason"):
            self.state.text(item.get(key), key)
        self.access.timestamp(item.get("approved_at"))
        extra = item.get("additional_passes")
        self.state.require(
            type(extra) is int and extra > 0, "Budget recovery requires positive additional passes"
        )
        sources = item.get("recovery_sources")
        history_seals = self.continuity_history_seals(item)
        root = value["repo_paths"][repo]
        self.state.text(item.get("decision_path"), "budget recovery decision path")
        decision = self.artifacts.absolute_file(item.get("decision_path"), value)
        self.state.require(
            self.access.guarded_sha(decision, value) == item.get("decision_sha256"),
            "Budget recovery decision seal mismatch",
        )
        approved = self.access.guarded_load(decision, value)
        for key in (
            "work_item",
            "repo",
            "approved_by",
            "user_authorization",
            "approval_question",
            "approved_at",
            "reason",
            "additional_passes",
            "recovery_sources",
            "used_passes",
            "effective_limit",
        ):
            self.state.require(
                approved.get(key) == item.get(key), "Budget recovery decision does not match accounting"
            )
        seen, used, prior_extra = set(), 0, 0
        prior_standard = None
        lineage = gate_lineage
        for source, expected in zip(sources, history_seals):
            self.state.text(source.get("contract_path"), "budget recovery source path")
            source_path = self.artifacts.absolute_file(source.get("contract_path"), value)
            resolved = self.artifacts.guarded_resolve(source_path, value)
            self.state.require(
                resolved not in visited and resolved not in seen, "Duplicate or cyclic budget recovery source"
            )
            seen.add(resolved)
            self.state.require(
                self.access.guarded_sha(source_path, value) == source.get("contract_sha256"),
                "Budget recovery contract seal mismatch",
            )
            old = self.artifacts.with_read_policy(
                self.access.guarded_load(source_path, value), self.artifacts.read_policy(value)
            )
            events = self.access.history(source_path.parent / repo, old)
            self.state.require(
                not self.access.pending_repo_recovery(source_path, old, repo, events),
                "Historical repo has an unsettled partial repair reservation",
            )
            self.state.require(not self.access.pending_slice_reservation_marker(source_path, old, repo, events),
                               "Historical repo has an unsettled slice repair reservation")
            self.state.require(
                repo in old.get("repos", [])
                and self.artifacts.guarded_resolve(old.get("repo_paths", {}).get(repo, ""), value)
                == self.artifacts.guarded_resolve(root, value),
                "Budget recovery repository mismatch",
            )
            self.state.require(
                old.get("budget_work_items", {}).get(repo, item["work_item"]) == item["work_item"],
                "Budget recovery work item mismatch",
            )
            # A previously carried allowance cannot be safely summed with independent histories.
            self.state.require(
                not old.get("budget_continuity"),
                "Nested continuity requires separate accounting; recovery refused",
            )
            if lineage is not None or expected is not None:
                if lineage is None:
                    lineage = self.access.lineage_factory(value, repo)
                audited = lineage.audit(source_path, visited, work_item=item["work_item"], expected=expected)
                self.state.require(
                    not lineage.cache[lineage.cache_key(resolved)][1],
                    "Nested historical grants require separate accounting; recovery refused",
                )
            else:
                audited = self.access.validate_history(
                    source_path,
                    repo,
                    visited_contracts=visited,
                    inherited_policy=self.artifacts.read_policy(value),
                )
            self.state.require(
                audited["run_id"] == source.get("run_id")
                and audited["state_path"] == source.get("state_path")
                and audited["state_sha256"] == source.get("state_sha256")
                and audited["review_fix_count"] == source.get("used_passes"),
                "Budget recovery source differs from audited history",
            )
            self.state.require(
                not any(grant.get("historical_budget_sources") for grant in audited["grants"]),
                "Nested historical grants require separate accounting; recovery refused",
            )
            used += audited["review_fix_count"]
            prior_extra += audited["granted_additional_passes"]
            old_policy = old.get("autonomy")
            if old_policy is not None:
                self.state.require(isinstance(old_policy, dict) and type(old_policy.get("review_fix_limit")) is int
                                   and old_policy["review_fix_limit"] >= 0, "Invalid historical autonomy review limit")
                source_standard = old_policy["review_fix_limit"]
            else:
                source_standard = self.standard_limit
            prior_standard = source_standard if prior_standard is None else max(prior_standard, source_standard)
        limit = prior_standard + prior_extra + extra
        self.state.require(
            item.get("used_passes") == used and item.get("effective_limit") == limit and used <= limit,
            "Budget recovery totals do not match audited histories and approval",
        )
        return item

    def continuity_declarations(self, value, *, historical=False):
        repos = value["repos"]
        continuity = value.get("budget_continuity", [])
        self.state.require(isinstance(continuity, list), "Invalid budget continuity")
        work_items = value.get("budget_work_items", {})
        self.state.require(
            isinstance(work_items, dict) and set(work_items) <= set(repos), "Invalid budget work items"
        )
        for work_item in work_items.values():
            self.state.text(work_item, "budget work item")
        continuity_keys = []
        continuity_sources = []
        for item in continuity:
            self.state.require(
                isinstance(item, dict) and item.get("repo") in repos, "Invalid continuity repo"
            )
            if item.get("slice_id") is not None:
                self.state.relative_path(item["slice_id"])
            continuity_keys.append((item["repo"], item.get("slice_id")))
            source = item.get("source_contract_path")
            if isinstance(source, str) and Path(source).is_absolute():
                source = self.artifacts.guard_path(source, value).resolve()
            continuity_sources.append((source, item["repo"], item.get("source_slice_id")))
        self.state.require(
            len(continuity_keys) == len(set(continuity_keys)), "Duplicate budget continuity scope"
        )
        self.state.require(
            len(continuity_sources) == len(set(continuity_sources)), "Duplicate budget continuity source"
        )
        successors = value.get("successor_scopes", [])
        self.state.require(
            isinstance(successors, list) and all(isinstance(item, dict) for item in successors),
            "Invalid successor scopes",
        )
        successor_keys = [
            (item.get("repo"), item.get("slice_id"), item.get("work_item")) for item in successors
        ]
        self.state.require(len(successor_keys) == len(set(successor_keys)), "Duplicate successor scope")
        continuity_work = {(item["repo"], item.get("slice_id"), item.get("work_item")) for item in continuity}
        if not historical or "successor_scopes" in value:
            self.state.require(
                set(successor_keys) == continuity_work, "Successor scope requires matching budget continuity"
            )
        for item in continuity:
            if item.get("slice_id") is None and item["repo"] in work_items:
                self.state.require(
                    item.get("work_item") == work_items[item["repo"]],
                    "Budget work item and continuity differ",
                )
        return continuity, work_items
