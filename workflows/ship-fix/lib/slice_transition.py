"""Validate and publish slice lifecycle transitions."""

from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any, NamedTuple


class SliceTransitionAccess(NamedTuple):
    SLICE_REVIEW_FIX_BUDGET: Any
    SLICE_TRANSITIONS: Any
    VERSION: Any
    absolute_file: Any
    agent_operation_seals: Any
    accept_review_findings: Any
    accepted_slices: Any
    bound: Any
    budget_continuity: Any
    capsule_handoff: Any
    check_event_seals: Any
    check_seals: Any
    check_set: Any
    checked_slice_schedule: Any
    contract: Any
    deliverable_binding: Any
    event_manifest: Any
    extend_seals: Any
    finding_proof: Any
    fresh: Any
    guarded_load: Any
    guarded_history: Any
    guarded_resolve: Any
    guarded_sha: Any
    has_bound_pre_review: Any
    history: Any
    in_scope: Any
    integration_checkpoint: Any
    manifest: Any
    match_delivery_reference: Any
    pending_repo_recovery: Any
    pending_slice_repo_recovery: Any
    pending_slice_plan_gap: Any
    pending_slice_failed_check: Any
    predecessor_provenance: Any
    read_policy: Any
    recheck_pre_review: Any
    repo_read_excludes: Any
    require: Any
    require_unreserved: Any
    requirement_amendment_suffix: Any
    review: Any
    review_source_matches: Any
    run_local_evidence_path: Any
    slice_matrix: Any
    slice_implementation_proof: Any
    slice_repair_proof: Any
    slice_gate_repair_proof: Any
    slice_pre_review_retry_proof: Any
    slice_repo_repair_proof: Any
    slice_plan_gap_proof: Any
    slice_failed_check_proof: Any
    slice_only_review_base: Any
    slicer: Any
    source_names: Any
    stale_binding: Any
    state: Any
    timestamp: Any
    transition_inputs: Any
    validate_review_deferral: Any


class TransitionEvidenceContext(NamedTuple):
    accepting: Any
    before: Any
    binding_recheck: Any
    continuation_limit: Any
    contract_path: Any
    data: Any
    deferring: Any
    events: Any
    final: Any
    final_files: Any
    item: Any
    names: Any
    previous: Any
    repo: Any
    request: Any
    sealed: Any
    slice_id: Any
    status: Any
    touched: Any
    value: Any


def validate_transition_evidence(context, *, access):
    """Validate state-specific evidence and update the prospective transition."""
    accepting = context.accepting
    before = context.before
    binding_recheck = context.binding_recheck
    continuation_limit = context.continuation_limit
    contract_path = context.contract_path
    data = context.data
    deferring = context.deferring
    events = context.events
    final = context.final
    final_files = context.final_files
    item = context.item
    names = context.names
    previous = context.previous
    repo = context.repo
    request = context.request
    sealed = context.sealed
    slice_id = context.slice_id
    status = context.status
    touched = context.touched
    value = context.value
    SLICE_REVIEW_FIX_BUDGET = access.SLICE_REVIEW_FIX_BUDGET
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    accepted_slices = access.accepted_slices
    bound = access.bound
    capsule_handoff = access.capsule_handoff
    check_set = access.check_set
    deliverable_binding = access.deliverable_binding
    finding_proof = access.finding_proof
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    has_bound_pre_review = access.has_bound_pre_review
    history = access.history
    match_delivery_reference = access.match_delivery_reference
    recheck_pre_review = access.recheck_pre_review
    require = access.require
    requirement_amendment_suffix = access.requirement_amendment_suffix
    review = access.review
    review_source_matches = access.review_source_matches
    run_local_evidence_path = access.run_local_evidence_path
    slice_matrix = access.slice_matrix
    state = access.state
    timestamp = access.timestamp
    if status == "implemented":
        require(set(item["depends_on"]) <= accepted_slices(contract_path, repo, set(item["depends_on"])),
                "Slice predecessors are not accepted")
        state.text(request.get("author_agent_id"), "slice author agent ID")
        data["author_agent_id"] = request["author_agent_id"]
        if (request.get("implementation_phase_id") is not None
                or value.get("telemetry_policy", {}).get("agent_slice_implementation_required")):
            base_manifest = access.manifest(value, repo, data["base_manifest"])
            sealed += access.slice_implementation_proof(contract_path, value, repo, slice_id,
                {**request, "at": data["at"]}, base_manifest, final)
        sealed += slice_matrix(value, repo, item, request.get("matrix_path"), final)
    elif status not in {"blocked", "capped"}:
        data["author_agent_id"] = previous["author_agent_id"]
    if binding_recheck:
        for key in ("deliverable_manifest_path", "pre_review_evidence_paths", "slice_pre_review_retry", "review_fingerprint",
                    "deferred_finding_ids", "review_deferral_paths"):
            data.pop(key, None)
    elif status == "edited-unverified":
        data.pop("slice_pre_review_retry", None)
        data.pop("review_acceptance_path", None)
        data.pop("deferred_finding_ids", None)
        data.pop("review_deferral_paths", None)
        action = request.get("action")
        require(action in {"review-fix", "integration-fix", "gate-fix"}, "Missing slice edit cause")
        paths, new_author = (capsule_handoff(contract_path, value, repo, request, previous, events,
                                             previous["author_agent_id"], previous["source_fingerprint"], slice_id)
                             if request.get("capsule_handoff") is not None else ([], None))
        sealed += paths
        if new_author:
            data["author_agent_id"] = new_author
        else:
            require(request.get("author_agent_id", data["author_agent_id"]) == previous["author_agent_id"],
                    "Slice repair must go to the slice author; replacement needs a human-approved handoff")
        if action == "review-fix":
            require(before == "needs-fix" and previous.get("review_path"), "Slice review fix needs findings")
            require(data["review_fix_count"] < data.get("review_fix_limit", SLICE_REVIEW_FIX_BUDGET),
                    "Slice review-fix budget exhausted")
            if value.get("telemetry_policy", {}).get("agent_slice_implementation_required"):
                sealed += access.slice_repair_proof(contract_path, value, repo, slice_id, events[-1][1], previous,
                                                    {**request, "at": data["at"]}, final)
            if request.get("repair_phase_id") is not None:
                identifier = request["repair_phase_id"]
                require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", identifier)
                        and identifier not in {".", ".."}, "Invalid slice repair phase ID")
                directory = Path(contract_path).parent / "telemetry"
                paths = [directory / f"{identifier}-{suffix}.json" for suffix in ("start", "end")]
                start, end = [guarded_load(absolute_file(path, value), value) for path in paths]
                expected = {"schema_version": VERSION, "run_id": value["run_id"], "workflow": value["workflow"],
                            "repo": repo, "slice_id": slice_id, "phase_id": identifier, "phase": "review-fix",
                            "action": action, "previous_state_path": str(events[-1][1]),
                            "previous_state_sha256": guarded_sha(events[-1][1], value), "round": previous["latest_review_round"]}
                require(all(all(boundary.get(key) == val for key, val in expected.items())
                            for boundary in (start, end)) and start.get("event") == "phase-start"
                        and end.get("event") == "phase-end" and end.get("start_sha256") == guarded_sha(paths[0], value)
                        and end.get("status") in {"passed", "failed", "blocked", "interrupted"}
                        and timestamp(previous["at"]) <= timestamp(start["at"]) <= timestamp(end["at"])
                        <= datetime.now(timezone.utc), "Slice repair phase binding mismatch")
                require(start.get("agent_id") == previous["author_agent_id"]
                        and end.get("agent_id") == (new_author or previous["author_agent_id"]),
                        "Slice repair phase author mismatch")
                require(not any(event.get("repair_phase_id") == identifier for _, _, event in events),
                        "Slice repair phase already used")
                prior_boundaries = start.get("prior_repair_boundaries", {})
                require(isinstance(prior_boundaries, dict), "Invalid prior repair boundary bindings")
                for path, expected_hash in prior_boundaries.items():
                    boundary = absolute_file(path, value)
                    require(boundary.parent == directory and guarded_sha(boundary, value) == expected_hash,
                            "Prior repair boundary changed")
                sealed += ([str(path) for path in paths] + list(prior_boundaries)
                           + access.agent_operation_seals(contract_path, value, end))
                if start.get("repair_recovery_path"):
                    recovery_path = run_local_evidence_path(start["repair_recovery_path"], Path(contract_path).parent,
                                                            value, "Partial repair recovery")
                    require(guarded_sha(recovery_path, value) == start.get("repair_recovery_sha256"),
                            "Partial repair recovery changed")
                    sealed.append(str(recovery_path))
                    recovery = guarded_load(recovery_path, value)
                    partial_id = recovery.get("phase_id")
                    require(isinstance(partial_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", partial_id)
                            and partial_id not in {".", ".."}, "Invalid partial repair phase ID")
                    partial_end = guarded_load(absolute_file(directory / f"{partial_id}-end.json", value), value)
                    checkpoint = run_local_evidence_path(partial_end.get("checkpoint_path"), Path(contract_path).parent,
                                                         value, "Partial repair checkpoint")
                    require(guarded_sha(checkpoint, value) == partial_end.get("checkpoint_sha256"),
                            "Partial repair checkpoint changed")
                    sealed.append(str(checkpoint))
                for path in prior_boundaries:
                    prior = guarded_load(path, value)
                    if prior.get("event") != "phase-start" or not prior.get("repair_recovery_path"):
                        continue
                    recovery_path = run_local_evidence_path(prior["repair_recovery_path"], Path(contract_path).parent,
                                                            value, "Partial repair recovery")
                    require(guarded_sha(recovery_path, value) == prior.get("repair_recovery_sha256"),
                            "Prior partial repair recovery changed")
                    recovery = guarded_load(recovery_path, value)
                    partial_id = recovery.get("phase_id")
                    require(isinstance(partial_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", partial_id)
                            and partial_id not in {".", ".."}, "Invalid partial repair phase ID")
                    partial_end = guarded_load(absolute_file(directory / f"{partial_id}-end.json", value), value)
                    checkpoint = run_local_evidence_path(partial_end.get("checkpoint_path"), Path(contract_path).parent,
                                                         value, "Partial repair checkpoint")
                    require(guarded_sha(checkpoint, value) == partial_end.get("checkpoint_sha256"),
                            "Prior partial repair checkpoint changed")
                    sealed += [str(recovery_path), str(checkpoint)]
            data["review_fix_count"] += 1
            applied_path = request.get("applied_path")
            result = guarded_load(absolute_file(applied_path, value), value)
            bound(value, repo, result)
            findings = guarded_load(previous["review_path"], value)
            state.applied(result, findings)
            finding_source = final
            if value.get("telemetry_policy", {}).get("agent_slice_implementation_required"):
                path = str(run_local_evidence_path(request.get("repair_source_manifest"), Path(contract_path).parent,
                                                   value, "Slice repair verification source"))
                repo_events = history(Path(contract_path).parent / repo, value)
                require(repo_events and repo_events[0][2].get("status") == "initialized",
                        "Slice repair requires initialized repository scope")
                initial = repo_events[0][2]
                finding_source = access.fresh(value, repo, path,
                    sorted(set(touched) | set(initial.get("source_scope", []))), initial.get("excludes", []))
                names_for_source = state.PathNames(finding_source["repo_path"], access.repo_read_excludes(value, repo))
                source_files, final_files = names_for_source.files(finding_source["files"]), names_for_source.files(final["files"])
                compared = set(final_files)
                if previous.get("integration_path"):
                    checkpoint = guarded_load(absolute_file(previous["integration_path"], value), value)
                    authority = guarded_load(absolute_file(checkpoint.get("authorization_path"), value), value)
                    if authority.get("kind") in {"autonomous-slice-repo-review-v1", "autonomous-slice-plan-gap-v1",
                                                 "autonomous-slice-failed-check-v2"}:
                        compared = set(source_files)
                require(all(source_files.get(key, state.MISSING) == final_files.get(key, state.MISSING) for key in compared)
                        and finding_source.get("head") == final.get("head"), "Slice repair verification source differs")
                sealed.append(path)
            require(set(previous.get("deferred_finding_ids", [])) <= {f["id"] for f in result["skipped"]},
                    "Deferred findings must be recorded as skipped")
            for entry in result["applied"]:
                original = next(f for f in findings["findings"] if f["id"] == entry["id"])
                require(entry.get("verification_kind") == original["verification_kind"], "Applied kind mismatch")
                require(entry.get("evidence_paths"), "Applied finding needs evidence")
                for p in entry["evidence_paths"]:
                    sealed += finding_proof(value, repo, p, finding_source, entry["id"], original["verification_kind"])
            sealed.append(applied_path)
        elif action == "gate-fix":
            require(before in {"implemented", "edited-unverified", "accepted"} and value.get("autonomy") is not None
                    and value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True,
                    "Slice gate fix requires an autonomous implemented slice")
            require(before != "accepted" or request.get("integration_path"),
                    "Accepted dependency gate fix requires its integration checkpoint")
            require(request.get("capsule_handoff") is None, "Slice gate fix must resume its author")
            sealed += access.slice_gate_repair_proof(contract_path, value, repo, slice_id, events[-1][1], previous,
                                                     {**request, "at": data["at"]}, final)
        else:
            require(before in {"accepted", "reviewed"}, "Integration fix applies to a reviewed or accepted slice")
            checkpoint_path = request.get("integration_path")
            if checkpoint_path:
                checkpoint = guarded_load(absolute_file(checkpoint_path, value), value)
                authorization = guarded_load(absolute_file(checkpoint.get("authorization_path"), value), value)
                if authorization.get("kind") == "autonomous-slice-repo-review-v1":
                    sealed += access.slice_repo_repair_proof(contract_path, value, repo, slice_id, events[-1][1], previous,
                                                              {**request, "at": data["at"]}, final)
                elif authorization.get("kind") == "autonomous-slice-plan-gap-v1":
                    sealed += access.slice_plan_gap_proof(contract_path, value, repo, slice_id, events[-1][1], previous,
                                                         {**request, "at": data["at"]}, final)
                elif authorization.get("kind") == "autonomous-slice-failed-check-v2":
                    sealed += access.slice_failed_check_proof(contract_path, value, repo, slice_id, events[-1][1], previous,
                                                              {**request, "at": data["at"]}, final)
        for key in ("accepted_files", "dependency_states", "review_fingerprint"):
            data.pop(key, None)
    delivery = None
    if status == "pre-review-passed":
        if request.get("slice_pre_review_retry") is not None:
            sealed += access.slice_pre_review_retry_proof(contract_path, value, repo, slice_id, events[-1][1],
                request["slice_pre_review_retry"], request.get("pre_review_evidence_paths"),
                request.get("integration_path") if request.get("action") == "dependency-recheck" else None)
        else:
            data.pop("slice_pre_review_retry", None)
        sealed += slice_matrix(value, repo, item, request.get("matrix_path", previous.get("matrix_path")), final)
        delivery, paths = deliverable_binding(value, repo, data.get("deliverable_manifest_path"), slice_item=item)
        check_source = final
        if value.get("telemetry_policy", {}).get("agent_slice_implementation_required"):
            path = str(run_local_evidence_path(request.get("pre_review_source_manifest"), Path(contract_path).parent,
                                               value, "Slice pre-review source"))
            initial_events = history(Path(contract_path).parent / repo, value)
            require(initial_events and initial_events[0][2].get("status") == "initialized",
                    "Slice checks require initialized repository scope")
            initial = initial_events[0][2]
            check_scope = sorted(set(touched) | set(initial.get("source_scope", [])))
            check_source = access.fresh(value, repo, path, check_scope, initial.get("excludes", []))
            source_files = names.files(check_source["files"])
            final_files_for_check = names.files(final["files"])
            compared = set(final_files_for_check)
            integration_path = request.get("integration_path") or previous.get("integration_path")
            if integration_path:
                checkpoint = guarded_load(absolute_file(integration_path, value), value)
                authority = guarded_load(absolute_file(checkpoint.get("authorization_path"), value), value)
                if authority.get("kind") in {"autonomous-slice-repo-review-v1", "autonomous-slice-plan-gap-v1",
                                             "autonomous-slice-failed-check-v2"}:
                    compared = names.keys(check_scope)
            require(check_source.get("repo_path") == final.get("repo_path") and check_source.get("head") == final.get("head")
                    and all(source_files.get(key, state.MISSING) == final_files_for_check.get(key, state.MISSING)
                            for key in compared),
                    "Slice check source does not contain the reviewed slice source")
            data["pre_review_source_manifest"] = path
            sealed.append(path)
        sealed += paths + check_set(value, repo, "pre_review_checks", request.get("pre_review_evidence_paths"),
                                    check_source, delivery=delivery, slice_id=slice_id)
    if status in {"needs-fix", "reviewed"} and continuation_limit is None and not deferring:
        data.pop("deferred_finding_ids", None)
        data.pop("review_deferral_paths", None)
        delivery, paths = deliverable_binding(value, repo, previous.get("deliverable_manifest_path"), slice_item=item)
        check_source = final
        if previous.get("pre_review_source_manifest"):
            initial = history(Path(contract_path).parent / repo, value)[0][2]
            check_source = access.fresh(value, repo, previous["pre_review_source_manifest"],
                sorted(set(touched) | set(initial.get("source_scope", []))), initial.get("excludes", []))
        sealed += paths + recheck_pre_review(value, repo, previous, check_source, delivery)
        prior_paths = [e[2]["review_path"] for e in events
                       if e[2]["status"] in {"needs-fix", "reviewed"} and not e[2].get("is_continuation")
                       and not e[2].get("deferral_applied")]
        result, paths = review(value, repo, request.get("review_path"), final, touched, prior_paths,
                               guarded_resolve(Path(contract_path).parent, value), previous.get("artifact_hashes", {}),
                               proof_source=check_source if previous.get("pre_review_source_manifest") else None)
        if delivery is not None:
            match_delivery_reference(result, delivery)
        contributions = {c["criterion_id"] for c in item["contributions"]}
        for applied in value.get("_amendments", []):
            if applied["criterion_id"] not in contributions:
                continue
            require(result.get("amendment_sha256") in requirement_amendment_suffix(value, applied["criterion_id"]),
                    "Slice review must assess the amended requirement")
        require(result["round"] == data["latest_review_round"] + 1, "Slice review rounds must increase by one")
        require(bool(result["findings"]) == (status == "needs-fix"), "Findings/status mismatch")
        data["latest_review_round"] = result["round"]
        data["review_fingerprint"] = final["fingerprint"]
        data.pop("agent_review_phase_id", None)
        if "agent_review_phase_id" in result:
            data["agent_review_phase_id"] = result["agent_review_phase_id"]
        sealed += paths
    if status == "accepted" or (accepting and has_bound_pre_review(value, repo)):
        delivery, paths = deliverable_binding(value, repo, previous.get("deliverable_manifest_path"), slice_item=item)
        sealed += paths + recheck_pre_review(value, repo, previous, final, delivery)
        require(review_source_matches(value, repo, previous, events, final), "Slice review is stale")
        accepted_review = guarded_load(absolute_file(previous["review_path"], value), value)
        if delivery is not None:
            match_delivery_reference(accepted_review, delivery)
        if not accepting:
            require(not accepted_review["findings"] or previous.get("review_acceptance_path") or
                    {f["id"] for f in accepted_review["findings"]} == set(previous.get("deferred_finding_ids", [])),
                    "Slice review has open findings")
    if status == "accepted":
        contributions = {c["criterion_id"] for c in item["contributions"]}
        for applied in value.get("_amendments", []):
            if applied["criterion_id"] not in contributions:
                continue
            require(accepted_review.get("amendment_sha256") in requirement_amendment_suffix(value, applied["criterion_id"]),
                    "Slice acceptance requires review of amended requirement")
        data["accepted_files"] = {p: final_files.get(names.key(p), state.MISSING) for p in touched}
        data["dependency_states"] = {}
        require(set(item["depends_on"]) <= accepted_slices(contract_path, repo, set(item["depends_on"])),
                "Slice predecessors need current source and dependency acceptance")
        for dep in item["depends_on"]:
            dep_events = history(Path(contract_path).parent / repo / "slices" / dep, value)
            require(dep_events and dep_events[-1][2]["status"] == "accepted", f"Predecessor not accepted: {dep}")
            data["dependency_states"][dep] = guarded_sha(dep_events[-1][1], value)
    return sealed, delivery


def slice_transition(contract_path, repo, slice_id, schedule_path, request_path, out, *, access):
    """Advance one slice through its own bounded lifecycle (own review budget), sequentially.

    The repo lifecycle is unchanged: it starts after every slice is accepted (see slice_gate) and keeps its own
    final review/fix budget over the whole repo diff.
    """
    SLICE_REVIEW_FIX_BUDGET = access.SLICE_REVIEW_FIX_BUDGET
    SLICE_TRANSITIONS = access.SLICE_TRANSITIONS
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    accept_review_findings = access.accept_review_findings
    accepted_slices = access.accepted_slices
    bound = access.bound
    budget_continuity = access.budget_continuity
    check_event_seals = access.check_event_seals
    check_seals = access.check_seals
    checked_slice_schedule = access.checked_slice_schedule
    contract = access.contract
    event_manifest = access.event_manifest
    extend_seals = access.extend_seals
    fresh = access.fresh
    guarded_load = access.guarded_load
    guarded_history = access.guarded_history
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    has_bound_pre_review = access.has_bound_pre_review
    history = access.history
    in_scope = access.in_scope
    integration_checkpoint = access.integration_checkpoint
    manifest = access.manifest
    pending_repo_recovery = access.pending_repo_recovery
    predecessor_provenance = access.predecessor_provenance
    read_policy = access.read_policy
    repo_read_excludes = access.repo_read_excludes
    require = access.require
    require_unreserved = access.require_unreserved
    slice_only_review_base = access.slice_only_review_base
    slicer = access.slicer
    source_names = access.source_names
    stale_binding = access.stale_binding
    state = access.state
    timestamp = access.timestamp
    transition_inputs = access.transition_inputs
    validate_review_deferral = access.validate_review_deferral
    value = contract(contract_path)
    if value.get("autonomy") is not None:
        SLICE_REVIEW_FIX_BUDGET = value["autonomy"]["slice_review_fix_limit"]
    slicer.require_setup(state, Path(contract_path), value, read_policy(value))
    require_unreserved(value, contract_path, repo)
    root = Path(contract_path).parent
    pinned_root = guarded_resolve(root, value)
    repo_directory = root / repo
    repo_events = [(number, repo_directory / path.name, event)
                   for number, path, event in guarded_history(pinned_root / repo, value, pinned=True)]
    require(not pending_repo_recovery(contract_path, value, repo, repo_events),
            "A pending repo partial repair reserves this repo")
    schedule, plan = checked_slice_schedule(value, repo, schedule_path)
    items = {i["id"]: i for i in schedule["slices"]}
    require(slice_id in items, "Unknown slice")
    continuity = budget_continuity(value, repo, contract_path, slice_id)
    item = items[slice_id]
    directory = Path(contract_path).parent / repo / "slices" / slice_id
    pinned_directory = pinned_root / repo / "slices" / slice_id
    events = [(number, directory / path.name, event)
              for number, path, event in guarded_history(pinned_directory, value, pinned=True)]
    previous = events[-1][2] if events else {}
    inherited_seals = {}
    for _, _, event in events:
        bound(value, repo, event)
        require(event.get("slice_id") == slice_id and event.get("schedule_sha256") == plan["schedule_sha256"],
                "Slice history belongs to a different slice or schedule")
        check_event_seals(value, repo, event, inherited_seals)
        inherited_seals = event.get("artifact_hashes", {})
    request = guarded_load(absolute_file(request_path, value), value)
    require(isinstance(request, dict), "Slice request must be an object")
    failed_reserved = access.pending_slice_failed_check(contract_path, repo)
    if failed_reserved:
        candidate_path = request.get("integration_path") or previous.get("integration_path")
        require(isinstance(candidate_path, str), "A failed-check repair reserves this repository")
        candidate = guarded_load(absolute_file(candidate_path, value), value)
        require(candidate.get("slice_id") == slice_id
                and candidate.get("authorization_path") == failed_reserved["reference"]["path"]
                and candidate.get("authorization_sha256") == failed_reserved["reference"]["sha256"]
                and slice_id in failed_reserved["authorization"]["execution_order"],
                "Slice transition differs from the reserved failed check")
    reserved = access.pending_slice_repo_recovery(contract_path, repo)
    if reserved:
        candidate_path = request.get("integration_path") or previous.get("integration_path")
        require(isinstance(candidate_path, str), "A slice repo repair reserves this repository")
        candidate = guarded_load(absolute_file(candidate_path, value), value)
        require(candidate.get("slice_id") == slice_id and
                candidate.get("authorization_path") == reserved["record"]["authorization_path"] and
                candidate.get("authorization_sha256") == reserved["record"]["authorization_sha256"] and
                slice_id in reserved["authorization"]["execution_order"],
                "Slice transition differs from the reserved repo repair")
    gap_reserved = access.pending_slice_plan_gap(contract_path, repo)
    require(not (reserved and gap_reserved), "Competing slice repair reservations")
    if gap_reserved:
        candidate_path = request.get("integration_path") or previous.get("integration_path")
        require(isinstance(candidate_path, str), "A slice plan-gap reserves this repository")
        candidate = guarded_load(absolute_file(candidate_path, value), value)
        require(candidate.get("slice_id") == slice_id
                and candidate.get("authorization_path") == gap_reserved["record"]["authorization_path"]
                and candidate.get("authorization_sha256") == gap_reserved["record"]["authorization_sha256"]
                and slice_id in gap_reserved["authorization"]["execution_order"],
                "Slice transition differs from the reserved plan-gap repair")
    inputs = transition_inputs.validate_slice_transition_input(
        value, repo, item, previous, request, require=require,
        has_bound_pre_review=has_bound_pre_review, stale_binding=stale_binding)
    status = inputs.status
    before = inputs.previous_status
    binding_recheck = inputs.binding_recheck
    accepting = inputs.accepting
    deferring = inputs.deferring
    continuation_path = request.get("continuation_path")
    continuation_limit = None
    if continuation_path:
        require(before == "capped" and status == "needs-fix", "Continuation requires capped -> needs-fix")
        auth_path = absolute_file(continuation_path, value)
        require(guarded_resolve(auth_path, value).is_relative_to(guarded_resolve(Path(contract_path).parent, value)),
                "Continuation authorization must be run-local")
        auth = guarded_load(auth_path, value)
        bound(value, repo, auth)
        require(auth.get("slice_id") == slice_id, "Wrong continuation slice")
        state.text(auth.get("user_authorization"), "human continuation authorization")
        require(auth.get("previous_state_path") == str(events[-1][1])
                and auth.get("previous_state_sha256") == guarded_sha(events[-1][1], value), "Wrong continuation state binding")
        require(timestamp(previous["at"]) <= timestamp(auth.get("approved_at")) <= datetime.now(timezone.utc),
                "Invalid continuation approval timestamp")
        extra = auth.get("additional_passes")
        require(type(extra) is int and extra > 0, "Continuation needs positive integer additional_passes")
        require(auth.get("author_agent_id") == previous.get("author_agent_id"), "Wrong continuation author")
        open_ids = {f["id"] for f in guarded_load(absolute_file(previous.get("review_path"), value), value)["findings"]}
        require(set(auth.get("finding_ids", [])) == open_ids, "Continuation finding scope differs")
        require(all(e.get("continuation_path") != str(auth_path) for _, _, e in events),
                "Continuation authorization already consumed")
        require(request.get("review_path", previous.get("review_path")) == previous.get("review_path"),
                "Continuation cannot replace the current review")
        require(request.get("author_agent_id", previous.get("author_agent_id")) == previous.get("author_agent_id"),
                "Continuation cannot replace the author")
        continuation_limit = max(previous.get("review_fix_limit", SLICE_REVIEW_FIX_BUDGET),
                                 previous.get("review_fix_count", 0)) + extra
    dependency_recheck = (before == "accepted" and status == "pre-review-passed"
                          and request.get("action") == "dependency-recheck" and request.get("integration_path"))
    if status in {"blocked", "capped"}:
        require(events, "Nothing to block yet")
        state.text(request.get("reason"), "blocker reason")
    elif (continuation_limit is None and not dependency_recheck and not accepting and not binding_recheck and not deferring
          and not (before in {"implemented", "edited-unverified", "accepted"} and status == "edited-unverified"
                   and request.get("action") == "gate-fix")):
        require(status in SLICE_TRANSITIONS.get(before, set()), f"Illegal slice transition: {before} -> {status}")
    require(before not in {"blocked", "capped"} or continuation_limit is not None or accepting,
            "Exhausted slice needs explicit human continuation")
    expected_out = directory / f"state-{len(events) + 1}.json"
    output = pinned_directory / expected_out.name
    require(guarded_resolve(Path(out).absolute(), value) == output, "Slice transition output must be next immutable state")
    names = source_names(value, repo)
    group = next(g for g in plan["groups"] if slice_id in g)
    barrier_path = request.get("batch_barrier_path") or previous.get("batch_barrier_path")
    siblings = set()
    if len(group) > 1:
        barrier = guarded_load(absolute_file(barrier_path, value), value)
        bound(value, repo, barrier)
        check_seals(barrier["artifact_hashes"], value)
        require(barrier["status"] == "closed" and sorted(barrier["members"]) == sorted(group),
                "A parallel group needs a closed barrier for exactly this group")
        require(barrier["results"][slice_id] == "passed", "This slice's writer did not finish passed")
        require(request.get("base_manifest", barrier["base_manifest"]) == barrier["base_manifest"],
                "A batch member's base is the batch start manifest")
        request.setdefault("base_manifest", barrier["base_manifest"])
        if status == "implemented":
            require(names.keys(request.get("touched", [])) == names.keys(barrier["owned"][slice_id]),
                    "Touched files must equal what the barrier attributed to this slice")
        for other, paths in barrier["owned"].items():
            if other != slice_id:
                siblings |= set(paths)
    base_path = request.get("base_manifest") or previous.get("base_manifest")
    base = manifest(value, repo, base_path)
    touched = sorted(set(previous.get("touched", [])) | set(request.get("touched", [])))
    require(set(previous.get("touched", [])) <= set(touched), "Slice touched files must not shrink")
    policies = read_policy(value)
    registry = pinned_root / repo / "scope-journals" / (state.digest(slice_id) + ".json")
    registry = state.guard_excluded_paths(registry, policies, pinned=True)
    journal = None
    if state.guarded_exists(registry, policies):
        binding = state.touched_scope.load_json(state, registry, policies)
        require(isinstance(binding, dict) and binding.get("slice_id") == slice_id and binding.get("root") == str(names.root),
                "Slice touched journal binding differs")
        journal_scope = Path(binding["scope"])
        journal_base = Path(binding["baseline"])
        journal = state.touched_scope.read(state, journal_scope, repo, names.root, journal_base, policies)
        require(journal is not None, "Missing slice touched journal")
        observed = state.touched_scope.observations(state, journal, names.root, journal_base, policies)
        confirmed = journal["initial"] | journal["confirmed"]
        require(names.keys(touched) == names.keys(confirmed), "Slice touched scope differs from confirmed changes")
        require(names.keys(observed) <= names.keys(confirmed), "Prepared source changed without scope-check")
    outside = [p for p in touched if not in_scope(p, item["write_scope"], names)]
    require(not outside, "Touched file outside slice write_scope: " + ", ".join(outside))
    carry_seals = []
    if (status == "implemented" and not events and value.get("original_review_base", {}).get("repo") == repo
            and not any(entry.get("repo") == repo and entry.get("slice_id") is None
                        for entry in value.get("budget_continuity", []))):
        carry_seals, owners, changed_paths = slice_only_review_base(
            value, repo, contract_path, touched, value["original_review_base"]["first_touch_baseline"],
            startup=base, slice_id=slice_id)
        missing = {path for path in changed_paths if owners[path] == slice_id} - names.keys(touched)
        require(not missing, "Slice omits predecessor changes: " + ", ".join(sorted(missing)))
    capture_scope = set(touched)
    candidate_checkpoint = request.get("integration_path") or previous.get("integration_path")
    if candidate_checkpoint:
        candidate = guarded_load(absolute_file(candidate_checkpoint, value), value)
        authority = guarded_load(absolute_file(candidate.get("authorization_path"), value), value)
        if authority.get("kind") in {"autonomous-slice-repo-review-v1", "autonomous-slice-plan-gap-v1",
                                     "autonomous-slice-failed-check-v2"}:
            start_source = manifest(value, repo, candidate.get("start_manifest"))
            capture_scope.update(start_source["files"])
    final = fresh(value, repo, request.get("source_manifest"), sorted(capture_scope))
    if deferring:
        require(touched == previous["touched"] and base_path == previous["base_manifest"],
                "Deferral cannot change slice scope or base")
        deferral_path, deferral = validate_review_deferral(contract_path, value, repo, events,
                                                            request["review_deferral_path"], final, slice_id)
        deferred_ids = sorted([*previous.get("deferred_finding_ids", []), deferral["finding_id"]])
        review_ids = {finding["id"] for finding in guarded_load(previous["review_path"], value)["findings"]}
        require((set(deferred_ids) == review_ids) == (status == "reviewed-with-findings"),
                "Deferral status does not match remaining findings")
    if binding_recheck:
        require(touched == previous["touched"] and base_path == previous["base_manifest"]
                and state.same_source(final, event_manifest(value, repo, previous), repo_read_excludes(value, repo)),
                "Binding recheck cannot change slice scope, base, or source")
    if accepting:
        require(set(request) <= {"status", "source_manifest", "base_manifest", "touched", "review_acceptance_path"},
                "Acceptance cannot change slice context")
        require(touched == previous["touched"] and base_path == previous["base_manifest"],
                "Acceptance cannot change slice scope or base")
        acceptance_path = accept_review_findings(contract_path, value, repo, events, request, final, slice_id)
    if continuation_limit is not None:
        require(final["fingerprint"] == previous["source_fingerprint"], "Continuation source must be unchanged")
        require(touched == previous["touched"] and base_path == previous["base_manifest"],
                "Continuation cannot change source scope or base")
    foreign, integration_seals, new_bindings = integration_checkpoint(
        value, repo, contract_path, plan, items, slice_id, previous, events, request, final)
    final_files = names.files(final["files"])
    require(not dependency_recheck or integration_seals, "Dependency recheck needs integration authorization")
    if dependency_recheck:
        require(all(final_files.get(names.key(name), state.MISSING) == recorded
                    for name, recorded in previous["accepted_files"].items()),
                "Dependency recheck cannot change this slice's source")
    bound_predecessors = previous.get("predecessor_states")
    if "predecessor_states" in request:
        require(status == "implemented" and not events,
                "Predecessor provenance only accompanies the first implementation")
        bound_predecessors = request["predecessor_states"]
    if bound_predecessors is not None and new_bindings:
        bound_predecessors = {identifier: new_bindings.get(identifier, binding)
                              for identifier, binding in bound_predecessors.items()}
    if integration_seals:
        require(set(items[slice_id]["depends_on"]) <= accepted_slices(
            contract_path, repo, set(items[slice_id]["depends_on"])),
            "Slice predecessors need current source and dependency acceptance")
    predecessor, predecessor_seals = set(), []
    if bound_predecessors is not None:
        predecessor, predecessor_seals = predecessor_provenance(
            value, repo, contract_path, items, slice_id, final, {"predecessor_states": bound_predecessors})
    changed = names.changed(base, final)
    unowned = changed - names.keys(touched) - names.keys(siblings) - foreign - predecessor
    require(not unowned,
            "Changes outside the slice's declared touched files: "
            + ", ".join(sorted(unowned)))
    data = {**previous, **request, "schema_version": VERSION, "run_id": value["run_id"], "repo": repo,
            "slice_id": slice_id, "sequence": len(events) + 1, "at": datetime.now(timezone.utc).isoformat(),
            "schedule_sha256": plan["schedule_sha256"], "base_manifest": base_path, "touched": touched,
            "batch_barrier_path": barrier_path,
            "source_fingerprint": final["fingerprint"]}
    if value.get("autonomy") is not None:
        require(state.timestamp(value["autonomy"]["approved_at"]) <= state.timestamp(data["at"]),
                "Autonomy authorization postdates lifecycle work")
    data.pop("deferral_applied", None)
    data.pop("review_deferral_path", None)
    if deferring:
        data["deferral_applied"] = True
        data["deferred_finding_ids"] = deferred_ids
        data["review_deferral_paths"] = [*previous.get("review_deferral_paths", []), deferral_path]
    if bound_predecessors is not None:
        data["predecessor_states"] = bound_predecessors
    if integration_seals:
        data["integration_path"] = integration_seals[0]
    for key in ("review_fix_count", "latest_review_round"):
        data[key] = previous.get(key, 0)
    if not events and continuity:
        total_limit = (SLICE_REVIEW_FIX_BUDGET if value.get("autonomy") is not None
                       else continuity["effective_limit"])
        data["review_fix_limit"] = max(0, total_limit - continuity["used_passes"])
        data["historical_used_passes"] = continuity["used_passes"]
    elif not events and value.get("autonomy") is not None:
        data["review_fix_limit"] = SLICE_REVIEW_FIX_BUDGET
    data["is_continuation"] = continuation_limit is not None
    if continuation_limit is not None:
        data["review_fix_limit"] = continuation_limit
    sealed = [contract_path, request.get("source_manifest"), request_path, base_path, *carry_seals, *integration_seals,
              *predecessor_seals]
    for applied in value.get("_amendments", []):
        sealed.append(applied["path"])
    if value.get("_amendment"):
        data["amendment_sha256"] = value["_amendment"]["sha256"]
    if continuation_limit is not None:
        sealed.append(continuation_path)
    if accepting:
        sealed.append(acceptance_path)
    if deferring:
        sealed.append(deferral_path)
    if events:
        sealed.append(str(events[-1][1]))
    context = TransitionEvidenceContext(
        accepting=accepting,
        before=before,
        binding_recheck=binding_recheck,
        continuation_limit=continuation_limit,
        contract_path=contract_path,
        data=data,
        deferring=deferring,
        events=events,
        final=final,
        final_files=final_files,
        item=item,
        names=names,
        previous=previous,
        repo=repo,
        request=request,
        sealed=sealed,
        slice_id=slice_id,
        status=status,
        touched=touched,
        value=value,
    )
    sealed, delivery = validate_transition_evidence(context, access=access)

    data["artifact_hashes"] = extend_seals(value, previous, [p for p in sealed if p], delivery)
    if journal:
        latest = state.touched_scope.read(state, journal_scope, repo, names.root, journal_base, policies)
        require(latest is not None, "Missing slice touched journal")
        observed = state.touched_scope.observations(state, latest, names.root, journal_base, policies)
        confirmed = latest["initial"] | latest["confirmed"]
        require(names.keys(touched) == names.keys(confirmed) and names.keys(observed) <= names.keys(confirmed),
                "Slice touched scope changed during transition")
        fresh(value, repo, request.get("source_manifest"), sorted(capture_scope))
    if status in {"pre-review-passed", "needs-fix", "reviewed", "accepted"} and data.get("pre_review_source_manifest"):
        repo_events = history(Path(contract_path).parent / repo, value)
        require(repo_events and repo_events[0][2].get("status") == "initialized", "Missing initialized repository scope")
        initial = repo_events[0][2]
        fresh(value, repo, data["pre_review_source_manifest"],
              sorted(set(touched) | set(initial.get("source_scope", []))), initial.get("excludes", []))
    state.write_once(output, data, pinned=True)
    return data
