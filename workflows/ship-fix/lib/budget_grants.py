"""Validate review budget grants."""

from pathlib import Path
from typing import Any, NamedTuple


class BudgetGrantAccess(NamedTuple):
    REVIEW_FIX_BUDGET: Any
    absolute_file: Any
    bound: Any
    budget_continuity: Any
    guarded_load: Any
    guarded_resolve: Any
    guarded_sha: Any
    historical_budget_sources: Any
    historical_budget_used: Any
    prior_lifecycle_event: Any
    require: Any
    review_budget: Any
    state: Any
    timestamp: Any


def apply_budget_grant(contract_path, value, repo, request, events, previous, data, recovery_path=None, *,
                       gate_lineage=None, access):
    """Validate a user's one-time run-local grant and return its sealed summary."""
    REVIEW_FIX_BUDGET = access.REVIEW_FIX_BUDGET
    if value.get("autonomy") is not None:
        REVIEW_FIX_BUDGET = value["autonomy"]["review_fix_limit"]
    absolute_file = access.absolute_file
    bound = access.bound
    budget_continuity = access.budget_continuity
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    historical_budget_sources = access.historical_budget_sources
    historical_budget_used = access.historical_budget_used
    prior_lifecycle_event = access.prior_lifecycle_event
    require = access.require
    review_budget = access.review_budget
    state = access.state
    timestamp = access.timestamp
    require(events and (request.get("status") != "edited-unverified" or recovery_path),
            "Grant application needs an existing state")
    path = absolute_file(request.get("budget_grant_path"), value)
    run_root = guarded_resolve(Path(contract_path).parent, value)
    require(guarded_resolve(path, value).is_relative_to(run_root), "Review-budget grant must be run-local")
    grant = guarded_load(path, value)
    bound(value, repo, grant)
    require(grant.get("workflow") == value["workflow"], "Wrong grant workflow")
    require(grant.get("contract_sha256") == guarded_sha(contract_path, value), "Grant contract binding mismatch")
    require(grant.get("approved_by") == "user", "Review-budget grant must be approved by the user")
    state.text(grant.get("reason"), "review-budget grant reason")
    state.text(grant.get("user_authorization"), "explicit user authorization")
    state.text(grant.get("approval_question"), "approval question")
    extra = grant.get("additional_passes")
    require(type(extra) is int and extra > 0, "Grant needs positive integer additional_passes")
    historical_sources = grant.get("historical_budget_sources", [])
    if recovery_path:
        require(grant.get("slice_repair_recovery_sha256") == guarded_sha(recovery_path, value) and not historical_sources,
                "Recovery grant must bind the recovery proof and preserve historical budget sources")
    else:
        require("slice_repair_recovery_sha256" not in grant, "Recovery grant needs a slice repair recovery")
    requested_historical, validated_sources = (historical_budget_sources(
        historical_sources, repo, value["workflow"], contract_path,
        {guarded_resolve(Path(contract_path).absolute(), value)}, gate_lineage, value=value) if historical_sources else (0, []))
    require(grant.get("historical_used_passes", 0) == requested_historical,
            "Historical budget usage total mismatch")
    require(historical_sources == validated_sources, "Historical budget source snapshot mismatch")
    approved = timestamp(grant.get("approved_at"))
    prior_path = events[-1][1]
    require(grant.get("previous_state_path") == str(prior_path)
            and grant.get("previous_state_sha256") == guarded_sha(prior_path, value), "Grant is bound to another state")
    require(timestamp(previous["at"]) <= approved <= timestamp(data["at"]),
            "Grant approval timestamp is stale or in the future")
    current_limit, prior_grants = review_budget(events, contract_path, value, repo)
    continuity = budget_continuity(value, repo, contract_path)
    require(not (continuity and historical_sources), "Cannot combine continuity and legacy historical sources")
    prior_historical = historical_budget_used(prior_grants)
    if historical_sources:
        require(requested_historical >= prior_historical, "Historical budget carryover cannot shrink")
    else:
        requested_historical = prior_historical
    historical_used = max(requested_historical, prior_historical)
    if not historical_sources and prior_historical:
        validated_sources = next(item["historical_budget_sources"] for item in reversed(prior_grants)
                                 if item.get("historical_used_passes", 0))
    prior_grants_used = sum(item["additional_passes"] for item in prior_grants)
    require((previous.get("review_fix_count", 0) >= current_limit if continuity else
             previous.get("review_fix_count", 0) + historical_used >= REVIEW_FIX_BUDGET + prior_grants_used),
            "Cumulative review-fix budget is not exhausted")
    require(all(item.get("previous_state_path") != str(prior_path) for item in prior_grants),
            "A grant was already issued for this state")
    require(recovery_path or data["source_fingerprint"] == previous["source_fingerprint"],
            "Grant cannot accompany source edits")
    for key in ("scope", "scope_path", "source_scope", "source_scope_path", "initial_manifest", "baseline_dir",
                "current_author_agent_id", "original_agent_id", "gate_fix_count", "latest_review_round"):
        require(data.get(key, previous.get(key)) == previous.get(key), f"Grant cannot change {key}")
    require(not {"applied_path", "gate_failure_path", "capsule_handoff", "matrix_path", "assessment_path",
                 "gate_evidence_paths", "pre_review_evidence_paths"} & set(request),
            "Grant application cannot include repair or replacement artifacts")

    before = previous["status"]
    if before == "needs-fix":
        target = "needs-fix"
        require(grant.get("purpose") == "review-fix", "needs-fix continuation requires review-fix grant")
        context = previous
    elif before in {"reviewed", "reviewed-with-findings", "gates-passed", "verified"}:
        target = before
        require(grant.get("purpose") == "plan-gap", "Plan-gap continuation needs a plan-gap grant")
        context = previous
    elif before == "capped":
        require(len(events) >= 2, "Capped state has no resumable context")
        context = prior_lifecycle_event(events)[2]
        target = context.get("status")
        require(target in {"needs-fix", "reviewed", "reviewed-with-findings", "gates-passed", "verified"},
                "Capped state has no resumable review or plan-gap context")
        require(grant.get("purpose") == ("review-fix" if target == "needs-fix" else "plan-gap"),
                "Grant purpose does not match capped state")
    else:
        raise ValueError("Review-budget grant can only continue needs-fix or capped state")
    if recovery_path:
        require(before == "needs-fix", "Recovery grant must start at needs-fix")
        target = "edited-unverified"
    require(request.get("status") == target, "Grant transition must preserve its review context")
    review_path = context.get("review_path")
    require(grant.get("review_path") == review_path and review_path, "Grant review binding mismatch")
    require(grant.get("review_sha256") == guarded_sha(review_path, value), "Grant review seal mismatch")
    require(grant.get("review_round") == context.get("latest_review_round"), "Grant review round mismatch")
    if grant["purpose"] == "review-fix":
        review = guarded_load(absolute_file(review_path, value), value)
        finding_ids = sorted(item["id"] for item in review["findings"])
        require(finding_ids and grant.get("finding_ids") == finding_ids,
                "Grant finding scope differs from open findings")
        require(not grant.get("criterion_ids"), "Review-fix grant cannot claim plan-gap criteria")
    else:
        criterion_ids = grant.get("criterion_ids")
        require(isinstance(criterion_ids, list) and criterion_ids
                and all(item in {c["id"] for c in value["criteria"] if repo in c["repos"]}
                        for item in criterion_ids), "Plan-gap grant needs valid criterion_ids")
        require(not grant.get("finding_ids"), "Plan-gap grant cannot claim review findings")
        assessment_path = grant.get("assessment_path")
        assessment_hash = grant.get("assessment_sha256")
        require((assessment_path is None) == (assessment_hash is None),
                "Plan-gap assessment reference needs both path and SHA-256")
        if assessment_path is not None:
            assessment_file = absolute_file(assessment_path, value)
            require(guarded_resolve(assessment_file, value).is_relative_to(run_root)
                    and guarded_sha(assessment_file, value) == assessment_hash, "Plan-gap assessment binding mismatch")
            require(context.get("assessment_path") in {None, str(assessment_file)},
                    "Plan-gap assessment differs from current lifecycle context")
    require(all(old.get("budget_grant", {}).get("path") != str(path) for _, _, old in events),
            "Review-budget grant already consumed")
    return target, {"path": str(path), "sha256": guarded_sha(path, value), "additional_passes": extra,
                    "reason": grant["reason"], "approved_by": grant["approved_by"],
                    "approved_at": grant["approved_at"], "user_authorization": grant["user_authorization"],
                    "approval_question": grant["approval_question"], "purpose": grant["purpose"],
                    "finding_ids": grant.get("finding_ids", []),
                    "criterion_ids": grant.get("criterion_ids", []),
                    "assessment_path": grant.get("assessment_path"),
                    "assessment_sha256": grant.get("assessment_sha256"),
                    **({"historical_used_passes": historical_used,
                        "historical_budget_sources": validated_sources} if historical_used else {})}
