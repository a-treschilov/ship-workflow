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
    amendment_recheck_gap,
    events,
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
        "amendment_recheck",
        "budget_grant_applied",
        "gate_fix_budget",
        "gate_fix_sources_sha256",
        "deferral_applied",
        "deferred_finding_ids",
        "review_deferral_paths",
        "agent_review_phase_id",
        "git_worktree_observation_path",
        "git_worktree_protected_paths",
    }
    require(not protected & set(request), "Request overrides certified lifecycle fields")
    status = request.get("status")
    descriptor_fields = {"autonomy_scope_descriptor_path", "autonomy_scope_descriptor_sha256"}
    present_descriptor_fields = descriptor_fields & set(request)
    require(not present_descriptor_fields or (status == "initialized" and present_descriptor_fields == descriptor_fields),
            "Autonomous scope descriptor requires a complete initialized transition")
    slice_source_fields = {"slice_source_scope_path", "slice_source_scope_sha256"}
    present_slice_source_fields = slice_source_fields & set(request)
    require(not present_slice_source_fields or (status == "initialized" and present_slice_source_fields == slice_source_fields
                                                and present_descriptor_fields == descriptor_fields),
            "Slice source scope requires a complete initialized descriptor")
    git_baseline_fields = {"git_slice_baselines_path", "git_slice_baselines_sha256"}
    present_git_baseline_fields = git_baseline_fields & set(request)
    require(not present_git_baseline_fields or (status == "initialized" and present_git_baseline_fields == git_baseline_fields
                                                and present_slice_source_fields == slice_source_fields),
            "Git slice baselines require their complete initialization proof")
    git_inventory_fields = {"git_worktree_inventory_path", "git_worktree_inventory_sha256"}
    present_git_inventory_fields = git_inventory_fields & set(request)
    require(not present_git_inventory_fields or (status == "initialized" and present_git_inventory_fields == git_inventory_fields
                                                 and present_descriptor_fields == descriptor_fields
                                                 and not present_slice_source_fields),
            "Git worktree inventory requires a complete unsliced initialization")
    bootstrap_fields = {"autonomy_bootstrap_path", "autonomy_bootstrap_sha256"}
    present_bootstrap_fields = bootstrap_fields & set(request)
    require(not present_bootstrap_fields or (status == "initialized" and present_bootstrap_fields == bootstrap_fields
                                            and present_descriptor_fields == descriptor_fields),
            "Autonomous bootstrap binding requires an initialized scope descriptor")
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
    implementation_fields = {"implementation_phase_id", "implementation_task_path", "implementation_capsule_path"}
    present_implementation_fields = implementation_fields & set(request)
    require(not present_implementation_fields or (status == "implemented" and present_implementation_fields == implementation_fields),
            "Implementation evidence requires the complete implemented-transition binding")
    require(
        "repair_phase_id" not in request or status == "edited-unverified",
        "Repair phase input requires edited-unverified",
    )
    require("matrix_refresh_phase_id" not in request or
            (status == "pre-review-passed" and isinstance(request.get("matrix_path"), str)),
            "Matrix refresh binding requires a pre-review matrix")
    require("pre_review_retry" not in request or status == "pre-review-passed",
            "Pre-review retry binding requires pre-review-passed")
    require("gate_retry" not in request or status == "gates-passed", "Gate retry binding requires gates-passed")
    repair_fields = {"repair_task_path", "repair_capsule_path", "repair_plan_path"}
    present_repair_fields = repair_fields & set(request)
    require(not present_repair_fields or (status == "edited-unverified" and request.get("action") == "review-fix"
                                         and present_repair_fields == repair_fields),
            "Bound review repair requires its complete task, capsule and plan")
    require("repair_matrix_path" not in request or (status == "edited-unverified" and request.get("action") == "review-fix"
                                                    and present_repair_fields == repair_fields),
            "Repair matrix binding requires a review-fix transition")
    gate_repair_fields = {"gate_repair_task_path", "gate_repair_capsule_path", "gate_repair_plan_path"}
    present_gate_repair_fields = gate_repair_fields & set(request)
    require(not present_gate_repair_fields or (status == "edited-unverified" and request.get("action") == "gate-fix"
                                              and present_gate_repair_fields == gate_repair_fields),
            "Bound gate repair requires its complete task, capsule and plan")
    require("gate_repair_matrix_path" not in request or (status == "edited-unverified" and request.get("action") == "gate-fix"
                                                         and present_gate_repair_fields == gate_repair_fields),
            "Gate repair matrix binding requires a bound gate-fix transition")
    plan_gap_fields = {"plan_gap_task_path", "plan_gap_capsule_path", "plan_gap_plan_path", "gap_assessment_path"}
    present_plan_gap_fields = plan_gap_fields & set(request)
    require(not present_plan_gap_fields or (status == "edited-unverified" and request.get("action") == "plan-gap"
                                           and present_plan_gap_fields == plan_gap_fields),
            "Bound plan-gap repair requires its complete task, capsule, plan and assessment")
    require("plan_gap_matrix_path" not in request or (status == "edited-unverified" and request.get("action") == "plan-gap"
                                                      and present_plan_gap_fields == plan_gap_fields),
            "Plan-gap matrix binding requires a bound plan-gap transition")
    require("current_capsule_path" not in request or (status == "edited-unverified"
            and ((request.get("action") == "review-fix" and present_repair_fields == repair_fields)
                 or (request.get("action") == "gate-fix" and present_gate_repair_fields == gate_repair_fields)
                 or (request.get("action") == "plan-gap" and present_plan_gap_fields == plan_gap_fields))),
            "Current capsule can change only with a bound repair")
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
    amendment_recheck = status == "edited-unverified" and request.get("action") == "amendment-recheck"
    binding_recheck = status == "edited-unverified" and request.get("action") in {"binding-recheck", "amendment-recheck"}
    if binding_recheck:
        require(
            before in {"pre-review-passed", "reviewed", "gates-passed", "verified"}
            and not previous.get("review_acceptance_path")
            and set(request) <= {"status", "action", "source_manifest", "scope_path", "baseline_dir"}
            and all(
                request.get(key, previous.get(key)) == previous.get(key)
                for key in ("scope_path", "baseline_dir")
            )
            and (bool(amendment_recheck_gap(contract_path, value, repo, previous, events)["criterion_ids"])
                 if amendment_recheck else stale_binding(value, repo, previous)),
            "Binding recheck needs a stale binding and a clean boundary",
        )
    sliced = repo in value.get("slice_schedules", {})
    recovery_path = request.get("slice_repair_recovery_path")
    plan_gap_recovery = request.get("slice_plan_gap_recovery_path")
    failed_check_recovery = request.get("slice_failed_check_recovery_path")
    require(sum(bool(path) for path in (recovery_path, plan_gap_recovery, failed_check_recovery)) <= 1,
            "Competing slice recovery paths")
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
            <= {"status", "action", "source_manifest", "scope_path", "slice_repair_recovery_path", "budget_grant_path"},
            "Slice repair recovery cannot override lifecycle fields or include a repair phase",
        )
        validate_history(contract_path, repo)
    if "slice_plan_gap_recovery_path" in request:
        require(plan_gap_recovery and sliced and before == "gates-passed" and status == "edited-unverified"
                and request.get("action") == "plan-gap" and not value.get("from_review")
                and value.get("telemetry_policy", {}).get("agent_plan_gap_required") is True
                and value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True,
                "Slice plan-gap recovery requires a bound gates-passed plan gap")
        require(set(request) <= {"status", "action", "source_manifest", "scope_path", "slice_plan_gap_recovery_path"},
                "Slice plan-gap recovery cannot override lifecycle fields")
        validate_history(contract_path, repo)
        recovery_path = plan_gap_recovery
    if "slice_failed_check_recovery_path" in request:
        require(failed_check_recovery and sliced and before in {"implemented", "edited-unverified", "reviewed", "reviewed-with-findings"}
                and status == "edited-unverified" and request.get("action") == "gate-fix" and not value.get("from_review")
                and value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True,
                "Failed-check recovery requires a bound sliced check failure")
        require(set(request) <= {"status", "action", "source_manifest", "scope_path", "slice_failed_check_recovery_path"},
                "Failed-check recovery cannot override lifecycle fields")
        validate_history(contract_path, repo)
        recovery_path = failed_check_recovery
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
        "agent_review_phase_id",
    }
    status = request.get("status")
    require(not protected & set(request), "Request overrides certified slice fields")
    require("slice_pre_review_retry" not in request or status == "pre-review-passed",
            "Slice check retry binding requires pre-review-passed")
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
