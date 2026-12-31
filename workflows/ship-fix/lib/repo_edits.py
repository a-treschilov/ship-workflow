"""Apply repository repair transitions using recorded evidence and budgets."""

from typing import Any, Callable, NamedTuple


class RepoEditContext(NamedTuple):
    contract_path: Any
    value: Any
    repo: Any
    request: Any
    events: Any
    previous: Any
    final: Any
    data: Any
    budget_limit: Any
    lineage: Any
    pending: Any


class RepoEditAccess(NamedTuple):
    require: Callable[..., Any]
    validate_repo_partial_retry: Callable[..., Any]
    phase_binding_recovery: Callable[..., Any]
    author_identity_recovery: Callable[..., Any]
    repair_phase: Callable[..., Any]
    capsule_handoff: Callable[..., Any]
    applied_findings: Callable[..., Any]
    sha: Callable[..., Any]
    absolute_file: Callable[..., Any]
    validate_repo_finding_freshness: Callable[..., Any]
    gate_failure_proof: Callable[..., Any]
    agent_repair_proof: Callable[..., Any]
    agent_gate_repair_proof: Callable[..., Any]
    require_independent_author: Callable[..., Any]


def apply_edit_transition(context, *, access, edit_actions):
    """Update the transition record and return the evidence paths to seal."""
    contract_path = context.contract_path
    value = context.value
    repo = context.repo
    request = context.request
    events = context.events
    previous = context.previous
    final = context.final
    data = context.data
    budget_limit = context.budget_limit
    lineage = context.lineage
    pending = context.pending
    require = access.require
    validate_repo_partial_retry = access.validate_repo_partial_retry
    phase_binding_recovery = access.phase_binding_recovery
    author_identity_recovery = access.author_identity_recovery
    repair_phase = access.repair_phase
    capsule_handoff = access.capsule_handoff
    applied_findings = access.applied_findings
    sha = access.sha
    absolute_file = access.absolute_file
    validate_repo_finding_freshness = access.validate_repo_finding_freshness
    gate_failure_proof = access.gate_failure_proof
    before = previous.get("status")
    policy = value.get("telemetry_policy", {}).get("repair_phase_required", False)
    identity_correction = request.get("author_identity_recovery_path") is not None
    inherited_seals = previous.get("artifact_hashes", {})
    recovery_path = (request.get("slice_repair_recovery_path") or request.get("slice_plan_gap_recovery_path")
                     or request.get("slice_failed_check_recovery_path"))
    EDITS = edit_actions
    sealed = []
    data.pop("review_acceptance_path", None)
    data.pop("deferred_finding_ids", None)
    data.pop("review_deferral_paths", None)
    action = request.get("action")
    require(action in EDITS - {"implement"}, "Missing edit cause")
    if value.get("from_review"):
        require(
            action == "plan-gap" and request.get("author_handoff"), "From-review fixes need author handoff"
        )
    elif policy and not recovery_path:
        if request.get("repo_repair_recovery_path"):
            require(before == "blocked" and action == "review-fix", "Invalid repo partial repair transition")
            paths, author, partial = validate_repo_partial_retry(
                contract_path,
                value,
                repo,
                events,
                request["repo_repair_recovery_path"],
                request.get("repair_phase_id"),
                final,
                request.get("applied_path"),
            )
            handoff = (
                {"capsule_path": partial["capsule_path"], "new_agent_id": author}
                if partial.get("capsule_path")
                else None
            )
            require(request.get("capsule_handoff") == handoff, "Retry handoff differs from observed author")
            sealed += paths
            data["current_author_agent_id"] = author
        elif request.get("phase_binding_recovery_path"):
            require(
                before == "blocked" and action == "review-fix",
                "Phase-binding recovery only resumes a blocked review-fix",
            )
            recovery_paths, recovered_handoff = phase_binding_recovery(
                contract_path, value, repo, request, events, final
            )
            require(
                request.get("capsule_handoff") == recovered_handoff,
                "Recovery capsule handoff differs from the recorded author handoff",
            )
            sealed += recovery_paths
            data["current_author_agent_id"] = recovered_handoff["new_agent_id"]
        elif identity_correction:
            recovery_path, recovered_author, recovery_seals = author_identity_recovery(
                contract_path, value, repo, request, events, final
            )
            sealed += recovery_seals
            data["current_author_agent_id"] = recovered_author
            data["author_identity_recovery_path"] = recovery_path
            sealed += repair_phase(
                contract_path, value, repo, request, events, expected_current_agent=recovered_author
            )
        else:
            sealed += repair_phase(contract_path, value, repo, request, events)
    if (
        request.get("capsule_handoff") is not None
        and not request.get("phase_binding_recovery_path")
        and not request.get("repo_repair_recovery_path")
    ):
        require(
            policy and not value.get("from_review"), "Capsule handoff needs a policy-enabled repair phase"
        )
        current = previous.get("current_author_agent_id") or previous.get("original_agent_id")
        paths, new_author = capsule_handoff(
            contract_path, value, repo, request, previous, events, current, previous["source_fingerprint"]
        )
        access.require_independent_author(contract_path, value, new_author, request.get("gap_assessment_path"))
        sealed += paths
        data["current_author_agent_id"] = new_author
    if action == "review-fix":
        recovered = bool(
            request.get("phase_binding_recovery_path") or request.get("repo_repair_recovery_path")
        )
        require(
            (before == "needs-fix" or recovered and before == "blocked") and previous.get("review_path"),
            "Review fix needs findings",
        )
        require(
            data["review_fix_count"] < budget_limit,
            "Review-fix budget exhausted. Bind a user-approved grant to the recovery"
            if recovery_path
            else "Review-fix budget exhausted",
        )
        data["review_fix_count"] += 1
        if not recovery_path:
            applied, proofs = applied_findings(
                value, repo, request.get("applied_path"), previous["review_path"], final
            )
            require(
                set(previous.get("deferred_finding_ids", [])) <= {f["id"] for f in applied["skipped"]},
                "Deferred findings must be recorded as skipped",
            )
            if request.get("repo_repair_recovery_path"):
                require(
                    set(partial["finding_ids"]) <= {item["id"] for item in applied["applied"]},
                    "Partial findings require confirmed proof",
                )
                evidence_paths = [p for item in applied["applied"] for p in item.get("evidence_paths", [])]
                require(
                    not {sha(absolute_file(p, value)) for p in evidence_paths}
                    & set(inherited_seals.values()),
                    "Partial repair requires fresh finding evidence",
                )
                sealed += validate_repo_finding_freshness(value, applied, pending[0], data["at"])
            sealed += proofs
        if not recovery_path and (request.get("repair_task_path") is not None or value.get("telemetry_policy", {}).get("agent_repair_required")):
            require(not recovery_path and not recovered and before == "needs-fix",
                    "Bound review repair does not support partial recovery")
            sealed += access.agent_repair_proof(contract_path, value, repo, events[-1][1], previous,
                                                {**request, "at": data["at"]}, final)
    if action == "plan-gap":
        require(data["review_fix_count"] < budget_limit, "Plan-gap repair budget exhausted")
        if request.get("slice_plan_gap_recovery_path"):
            require(before == "gates-passed" and recovery_path == request["slice_plan_gap_recovery_path"]
                    and bool(value.get("slice_schedules", {}).get(repo)) and not value.get("from_review"),
                    "Slice plan-gap recovery requires a sliced gates-passed state")
        elif request.get("plan_gap_task_path") is not None or value.get("telemetry_policy", {}).get("agent_plan_gap_required"):
            require(before == "gates-passed" and not recovery_path and not value.get("from_review")
                    and not value.get("slice_schedules", {}).get(repo),
                    "Bound plan-gap repair requires an unsliced gates-passed state")
            sealed += access.agent_gate_repair_proof(contract_path, value, repo, events[-1][1], previous,
                                                     {**request, "at": data["at"]}, final)
        data["review_fix_count"] += 1
    if action == "gate-fix":
        if request.get("slice_failed_check_recovery_path"):
            require(recovery_path == request["slice_failed_check_recovery_path"], "Failed-check recovery differs")
        elif request.get("gate_repair_task_path") is not None or value.get("telemetry_policy", {}).get("agent_gate_repair_required"):
            require(lineage.summary(data["gate_fix_count"])["remaining_attempts"] > 0, "Gate-fix budget exhausted")
            require(before in {"implemented", "edited-unverified", "reviewed", "reviewed-with-findings"} and not recovery_path,
                    "Bound gate repair requires a whole-repository implementation or reviewed state")
            sealed += access.agent_gate_repair_proof(contract_path, value, repo, events[-1][1], previous,
                                                     {**request, "at": data["at"]}, final)
        else:
            require(lineage.summary(data["gate_fix_count"])["remaining_attempts"] > 0, "Gate-fix budget exhausted")
            sealed += gate_failure_proof(value, repo, request.get("gate_failure_path"), previous)
        if not request.get("slice_failed_check_recovery_path"):
            data["gate_fix_count"] += 1
    for key in ("gate_evidence_paths", "assessment_path"):
        data.pop(key, None)
    if request.get("repo_repair_recovery_path"):
        data.pop("pre_review_evidence_paths", None)
    if recovery_path:
        for key in (
            "pre_review_evidence_paths",
            "repair_phase_id",
            "slice_id",
            "capsule_handoff",
            "phase_binding_recovery_path",
            "author_identity_recovery_path",
        ):
            data.pop(key, None)
    return sealed, recovery_path
