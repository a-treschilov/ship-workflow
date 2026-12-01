"""Validate repository and slice transition inputs before state publication."""

from typing import Any, NamedTuple


class TransitionInput(NamedTuple):
    status: Any
    previous_status: Any
    binding_recheck: bool
    sliced: bool
    recovery_path: Any
    repair_phase_required: bool


class SliceTransitionInput(NamedTuple):
    status: Any
    previous_status: Any
    binding_recheck: bool
    accepting: bool
    deferring: bool


def validate_transition_input(
    contract_path,
    value,
    repo,
    previous,
    request,
    pending,
    *,
    require,
    has_bound_pre_review,
    stale_binding,
    validate_history,
):
    """Check immutable fields and input-specific transition restrictions."""
    if pending:
        require(
            request.get("status") == "edited-unverified"
            and request.get("repo_repair_recovery_path") == pending[1].get("repair_recovery_path")
            and request.get("repair_phase_id") == pending[1].get("phase_id"),
            "A pending repo partial repair reserves this repo",
        )
    protected = {
        "review_fingerprint",
        "artifact_hashes",
        "initial_manifest",
        "code_only",
        "schema_version",
        "run_id",
        "repo",
        "sequence",
        "at",
        "current_author_agent_id",
        "review_fix_limit",
        "review_fix_grants",
        "budget_grant",
        "amendment_sha256",
        "amendment_applied",
        "fix_requirement_amendment_path",
        "fix_requirement_amendment_sha256",
        "fix_requirement_amendment_applied",
        "budget_grant_applied",
        "gate_fix_budget",
        "gate_fix_sources_sha256",
        "deferral_applied",
        "deferred_finding_ids",
        "review_deferral_paths",
    }
    require(not protected & set(request), "Request overrides certified lifecycle fields")
    status = request.get("status")
    if has_bound_pre_review(value, repo):
        require(
            "pre_review_evidence_paths" not in request or status == "pre-review-passed",
            "Pre-review evidence can change only before review",
        )
        require(
            "slice_gate_path" not in request
            or status in {"implemented", "pre-review-passed", "edited-unverified"},
            "Slice gate cannot change after pre-review",
        )
    require(
        "original_agent_id" not in request
        or (status == "implemented" and "original_agent_id" not in previous),
        "Request overrides original implementer agent ID",
    )
    require(
        "repair_phase_id" not in request or status == "edited-unverified",
        "Repair phase input requires edited-unverified",
    )
    require(
        "capsule_handoff" not in request or status == "edited-unverified",
        "Capsule handoff requires edited-unverified",
    )
    require(
        "phase_binding_recovery_path" not in request or status == "edited-unverified",
        "Phase-binding recovery requires edited-unverified",
    )
    require(
        "author_identity_recovery_path" not in request or status == "edited-unverified",
        "Author-identity recovery requires edited-unverified",
    )
    require(
        "repo_repair_recovery_path" not in request or (pending and status == "edited-unverified"),
        "Repo partial repair requires a reserved retry",
    )
    policy = value.get("telemetry_policy", {}).get("repair_phase_required", False)
    if status not in {"needs-fix", "reviewed"}:
        require("review_path" not in request, "Review input is only accepted by a review transition")
    if status != "gates-passed":
        require("gate_evidence_paths" not in request, "Gate evidence requires gates-passed transition")
    if status != "verified":
        require("assessment_path" not in request, "Assessment requires verified transition")
    if "deliverable_manifest_path" in request:
        require(status == "pre-review-passed", "Deliverable manifest can change only before review")
    before = previous.get("status")
    binding_recheck = status == "edited-unverified" and request.get("action") == "binding-recheck"
    if binding_recheck:
        require(
            before in {"pre-review-passed", "reviewed", "gates-passed", "verified"}
            and not previous.get("review_acceptance_path")
            and set(request) <= {"status", "action", "source_manifest", "scope_path", "baseline_dir"}
            and all(
                request.get(key, previous.get(key)) == previous.get(key)
                for key in ("scope_path", "baseline_dir")
            )
            and stale_binding(value, repo, previous),
            "Binding recheck needs a stale binding and a clean boundary",
        )
    sliced = repo in value.get("slice_schedules", {})
    recovery_path = request.get("slice_repair_recovery_path")
    if "slice_repair_recovery_path" in request:
        require(
            recovery_path
            and sliced
            and before == "needs-fix"
            and status == "edited-unverified"
            and request.get("action") == "review-fix"
            and not value.get("from_review"),
            "Slice repair recovery requires needs-fix -> edited-unverified for a sliced repo",
        )
        require(
            set(request)
            <= {"status", "action", "source_manifest", "slice_repair_recovery_path", "budget_grant_path"},
            "Slice repair recovery cannot override lifecycle fields or include a repair phase",
        )
        validate_history(contract_path, repo)
    return TransitionInput(status, before, binding_recheck, sliced, recovery_path, policy)


def validate_slice_transition_input(
    value, repo, item, previous, request, *, require, has_bound_pre_review, stale_binding
):
    """Check immutable slice fields and input-specific transition restrictions."""
    protected = {
        "review_fingerprint",
        "artifact_hashes",
        "accepted_files",
        "dependency_states",
        "schema_version",
        "run_id",
        "repo",
        "slice_id",
        "sequence",
        "at",
        "schedule_sha256",
        "review_fix_count",
        "latest_review_round",
        "review_fix_limit",
        "is_continuation",
        "historical_used_passes",
        "deferral_applied",
        "deferred_finding_ids",
        "review_deferral_paths",
    }
    status = request.get("status")
    require(not protected & set(request), "Request overrides certified slice fields")
    if has_bound_pre_review(value, repo):
        require(
            "pre_review_evidence_paths" not in request or status == "pre-review-passed",
            "Slice pre-review evidence can change only before review",
        )
    if "deliverable_manifest_path" in request:
        require(status == "pre-review-passed", "Deliverable manifest can change only before review")
    require(
        "capsule_handoff" not in request or request.get("status") == "edited-unverified",
        "Capsule handoff requires edited-unverified",
    )
    before = previous.get("status")
    binding_recheck = status == "edited-unverified" and request.get("action") == "binding-recheck"
    if binding_recheck:
        require(
            before in {"pre-review-passed", "reviewed"}
            and not previous.get("review_acceptance_path")
            and set(request) <= {"status", "action", "source_manifest", "base_manifest", "touched"}
            and stale_binding(value, repo, previous, slice_item=item),
            "Binding recheck needs a stale binding and a clean slice boundary",
        )
    accepting = before == "capped" and status == "reviewed-with-findings"
    deferring = "review_deferral_path" in request
    if deferring:
        require(
            before == "needs-fix" and status in {"needs-fix", "reviewed-with-findings"},
            "Deferral requires a current needs-fix slice review",
        )
        require(
            set(request) <= {"status", "source_manifest", "base_manifest", "touched", "review_deferral_path"},
            "Deferral cannot change slice context",
        )
    require("review_acceptance_path" not in request or accepting, "Unexpected acceptance path")
    return SliceTransitionInput(status, before, binding_recheck, accepting, deferring)
