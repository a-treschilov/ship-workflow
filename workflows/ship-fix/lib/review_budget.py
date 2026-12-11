"""Derive review repair budgets from immutable grants and historical state."""

from pathlib import Path
from typing import Any, Callable, NamedTuple


class ReviewBudgetAccess(NamedTuple):
    absolute_file: Callable[..., Any]
    bound: Callable[..., Any]
    budget_continuity: Callable[..., Any]
    check_gate_budget_event: Callable[..., Any]
    continuity_history_seals: Callable[..., Any]
    fix_amendment_records: Callable[..., Any]
    guarded_load: Callable[..., Any]
    guarded_resolve: Callable[..., Any]
    historical_budget_sources: Callable[..., Any]
    prior_lifecycle_event: Callable[..., Any]
    read_policy: Callable[..., Any]
    require: Callable[..., Any]
    sha: Callable[..., Any]
    timestamp: Callable[..., Any]
    with_read_policy: Callable[..., Any]


def review_budget(
    events,
    contract_path=None,
    value=None,
    repo=None,
    visited_contracts=None,
    *,
    gate_lineage=None,
    certificate=None,
    access,
    state,
    version,
    standard_limit,
):
    """Derive repo-level review budget only from grants applied in immutable states."""
    absolute_file = access.absolute_file
    bound = access.bound
    budget_continuity = access.budget_continuity
    check_gate_budget_event = access.check_gate_budget_event
    continuity_history_seals = access.continuity_history_seals
    fix_amendment_records = access.fix_amendment_records
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    historical_budget_sources = access.historical_budget_sources
    prior_lifecycle_event = access.prior_lifecycle_event
    read_policy = access.read_policy
    require = access.require
    sha = access.sha
    timestamp = access.timestamp
    with_read_policy = access.with_read_policy
    grants, seen_paths, predecessors = [], set(), set()
    active_contracts = set(visited_contracts or ())
    if contract_path:
        active_contracts.add(guarded_resolve(Path(contract_path).absolute(), value))
    continuity = (
        budget_continuity(
            value, repo, contract_path, visited_contracts=active_contracts, gate_lineage=gate_lineage
        )
        if value is not None and contract_path
        else None
    )
    if continuity:
        total_limit = standard_limit if value is not None and value.get("autonomy") is not None else continuity["effective_limit"]
        base_limit = max(0, total_limit - continuity["used_passes"])
    else:
        base_limit = standard_limit
    carried_over, carried_sources = 0, []
    expect_budget = bool(continuity and any(continuity_history_seals(continuity)))
    certificate_checked = False
    state_hashes = []
    contract_seal = (str(contract_path), sha(contract_path)) if gate_lineage is not None else None
    run_root = guarded_resolve(Path(events[0][1]).parent.parent.absolute(), value) if events else None
    base_criteria = value.get("criteria", []) if value is not None else []
    fix_additions = []
    if value is not None and value.get("workflow") == "fix" and contract_path:
        base = with_read_policy(guarded_load(contract_path, value), read_policy(value))
        fix_additions = fix_amendment_records(contract_path, base)
        if fix_additions:
            base_criteria = base["criteria"]
    for index, (_, event_path, event) in enumerate(events):
        grant = event.get("budget_grant")
        require(
            bool(event.get("budget_grant_applied")) == (grant is not None),
            "Review-budget grant application marker mismatch",
        )
        if grant is not None:
            require(isinstance(grant, dict), "Malformed applied review-budget grant")
            path = absolute_file(grant.get("path"), value)
            require(guarded_resolve(path, value).is_relative_to(run_root), "Review-budget grant must be run-local")
            require(path not in seen_paths, "Review-budget grant already applied")
            seen_paths.add(path)
            data = guarded_load(path, value)
            require(
                isinstance(data, dict) and sha(path) == grant.get("sha256"),
                "Review-budget grant seal mismatch",
            )
            require(
                index > 0
                and data.get("previous_state_path") == str(events[index - 1][1])
                and data.get("previous_state_sha256") == sha(events[index - 1][1]),
                "Review-budget grant predecessor binding mismatch",
            )
            state.text(data.get("reason"), "review-budget grant reason")
            state.text(data.get("user_authorization"), "explicit user authorization")
            state.text(data.get("approval_question"), "approval question")
            approved_at = timestamp(data.get("approved_at"))
            require(
                timestamp(events[index - 1][2]["at"]) <= approved_at <= timestamp(event["at"]),
                "Review-budget grant approval time is outside its state boundary",
            )
            require(event.get("budget_grant_applied") is True, "Grant summary lacks application marker")
            purpose = data.get("purpose")
            require(purpose in {"review-fix", "plan-gap"}, "Invalid review-budget grant purpose")
            predecessor_event = events[index - 1][2]
            context_event = (
                prior_lifecycle_event(events[:index])[2]
                if predecessor_event.get("status") == "capped"
                else predecessor_event
            )
            recovery_path = event.get("slice_repair_recovery_path")
            if recovery_path:
                recovery_hash = sha(absolute_file(recovery_path, value))
                prior_limit = max(
                    0, base_limit + sum(item["additional_passes"] for item in grants) - carried_over
                )
                require(
                    predecessor_event.get("status") == "needs-fix"
                    and purpose == "review-fix"
                    and event.get("status") == "edited-unverified"
                    and event.get("action") == "review-fix"
                    and predecessor_event.get("review_fix_count", 0) >= prior_limit
                    and event.get("review_fix_count") == predecessor_event.get("review_fix_count", 0) + 1
                    and data.get("slice_repair_recovery_sha256") == recovery_hash
                    and event.get("artifact_hashes", {}).get(recovery_path) == recovery_hash
                    and not data.get("historical_budget_sources"),
                    "Grant does not bind an exhausted slice repair recovery",
                )
            else:
                require(
                    "slice_repair_recovery_sha256" not in data
                    and event.get("status") == context_event.get("status")
                    and event.get("source_fingerprint") == predecessor_event.get("source_fingerprint"),
                    "Grant event changed its review context or source",
                )
            require(
                data.get("review_path") == context_event.get("review_path")
                and data.get("review_round") == context_event.get("latest_review_round"),
                "Grant review context binding mismatch",
            )
            review_path = absolute_file(data.get("review_path"), value)
            require(sha(review_path) == data.get("review_sha256"), "Grant review seal mismatch")
            review_data = guarded_load(review_path, value)
            if value is not None:
                bound(value, repo, review_data)
            require(
                purpose == ("review-fix" if context_event.get("status") == "needs-fix" else "plan-gap"),
                "Grant purpose does not match bound lifecycle state",
            )
            if purpose == "review-fix":
                ids = sorted(item["id"] for item in review_data.get("findings", []))
                require(
                    ids and data.get("finding_ids") == ids and not data.get("criterion_ids"),
                    "Grant finding scope differs from bound review",
                )
            else:
                criteria = data.get("criterion_ids")
                require(
                    isinstance(criteria, list) and criteria and not data.get("finding_ids"),
                    "Plan-gap grant lacks criterion scope",
                )
                if value is not None:
                    available = list(base_criteria)
                    for addition in fix_additions:
                        if (
                            addition["anchor_sequences"][repo] < events[index][0]
                            and timestamp(addition["at"]) <= approved_at
                        ):
                            available.extend(addition["criteria"])
                    known = {item["id"] for item in available if repo in item["repos"]}
                    require(set(criteria) <= known, "Plan-gap grant references unknown criteria")
                assessment_path, assessment_hash = data.get("assessment_path"), data.get("assessment_sha256")
                require(
                    (assessment_path is None) == (assessment_hash is None),
                    "Plan-gap assessment reference needs both path and SHA-256",
                )
                if assessment_path is not None:
                    assessment_file = absolute_file(assessment_path, value)
                    require(
                        guarded_resolve(assessment_file, value).is_relative_to(run_root)
                        and sha(assessment_file) == assessment_hash,
                        "Plan-gap assessment binding mismatch",
                    )
            if value is not None:
                require(
                    data.get("schema_version") == version
                    and data.get("run_id") == value["run_id"]
                    and data.get("workflow") == value["workflow"]
                    and data.get("repo") == repo
                    and data.get("contract_sha256") == sha(contract_path),
                    "Review-budget grant run/contract binding mismatch",
                )
            require(data.get("approved_by") == "user", "Review-budget grant lacks user approval")
            state.text(data.get("user_authorization"), "explicit user authorization")
            state.text(data.get("reason"), "review-budget grant reason")
            extra = data.get("additional_passes")
            require(type(extra) is int and extra > 0, "Invalid applied review-budget grant")
            historical_sources = data.get("historical_budget_sources", [])
            if historical_sources:
                require(continuity is None, "Cannot combine continuity and legacy historical sources")
                historical_used, validated_sources = historical_budget_sources(
                    historical_sources,
                    repo,
                    value["workflow"] if value is not None else data["workflow"],
                    contract_path,
                    active_contracts,
                    gate_lineage,
                    value=value,
                )
                require(
                    data.get("historical_used_passes") == historical_used,
                    "Historical budget usage total mismatch",
                )
                require(historical_sources == validated_sources, "Historical budget source snapshot mismatch")
                require(historical_used >= carried_over, "Historical budget carryover cannot shrink")
                carried_over = historical_used
                carried_sources = validated_sources
            predecessor = data.get("previous_state_path")
            require(predecessor not in predecessors, "Multiple grants bound to one predecessor state")
            predecessors.add(predecessor)
            summary = {
                **grant,
                "additional_passes": extra,
                "reason": data.get("reason"),
                "approved_by": data.get("approved_by"),
                "approved_at": data.get("approved_at"),
                "user_authorization": data.get("user_authorization"),
                "approval_question": data.get("approval_question"),
                "purpose": data.get("purpose"),
                "finding_ids": data.get("finding_ids", []),
                "criterion_ids": data.get("criterion_ids", []),
                "assessment_path": data.get("assessment_path"),
                "assessment_sha256": data.get("assessment_sha256"),
            }
            if carried_over:
                summary.update(
                    {"historical_used_passes": carried_over, "historical_budget_sources": carried_sources}
                )
            grants.append(summary)
        expected_limit = max(0, base_limit + sum(item["additional_passes"] for item in grants) - carried_over)
        if "review_fix_limit" in event:
            require(
                event["review_fix_limit"] == expected_limit, "Review-fix limit disagrees with applied grants"
            )
        if "review_fix_grants" in event:
            require(
                event["review_fix_grants"] == grants, "Review-fix grant history disagrees with applied grants"
            )
        if gate_lineage is not None:
            budget = check_gate_budget_event(events, index, contract_seal, gate_lineage, expect_budget)
            expect_budget = expect_budget or "gate_fix_budget" in event
            if certificate is not None and not certificate_checked:
                state_hashes.append((event_path.name, sha(event_path)))
                if certificate.get("state_path") == str(event_path):
                    require(
                        event["status"] == "verified"
                        and state.digest(certificate.get("gate_fix_budget")) == state.digest(budget)
                        and certificate.get("gate_fix_history_sha256")
                        == gate_lineage.history_hash(contract_seal[1], state_hashes),
                        "Completion certificate gate-fix budget/history mismatch",
                    )
                    certificate_checked = True
    require(certificate is None or certificate_checked, "Missing gate-fix certificate state")
    return max(0, base_limit + sum(item["additional_passes"] for item in grants) - carried_over), grants
