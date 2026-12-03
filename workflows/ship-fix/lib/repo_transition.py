"""Validate and publish repository lifecycle transitions."""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple


class RepoTransitionAccess(NamedTuple):
    EDITS: Any
    GateFixLineage: Any
    REVIEW_FIX_BUDGET: Any
    TERMINAL: Any
    TRANSITIONS: Any
    VERSION: Any
    absolute_file: Any
    accept_review_findings: Any
    applied_findings: Any
    apply_budget_grant: Any
    assessment: Any
    author_identity_recovery: Any
    bound: Any
    budget_continuity: Any
    capsule_handoff: Any
    check_event_seals: Any
    check_gate_sources_current: Any
    check_related_budgets: Any
    check_seals: Any
    check_set: Any
    check_slice_delivery: Any
    checked_slice_schedule: Any
    contract: Any
    deliverable_binding: Any
    event_manifest: Any
    extend_seals: Any
    fresh: Any
    gate_failure_proof: Any
    guarded_load: Any
    guarded_history: Any
    guarded_resolve: Any
    guarded_sha: Any
    has_bound_pre_review: Any
    history: Any
    manifest: Any
    match_delivery_reference: Any
    matrix: Any
    pending_repo_recovery: Any
    phase_binding_recovery: Any
    preflight: Any
    prepare_slice_gate: Any
    prior_lifecycle_event: Any
    read_policy: Any
    recheck_pre_review: Any
    repair_phase: Any
    repo_edits: Any
    repo_read_excludes: Any
    require: Any
    require_unreserved: Any
    requirement_amendment: Any
    review: Any
    review_budget: Any
    review_source_matches: Any
    scope_amendment: Any
    scope_input: Any
    slice_repair_recovery: Any
    slicer: Any
    source_names: Any
    stale_binding: Any
    state: Any
    successor_review_base: Any
    successor_review_packet: Any
    transition_inputs: Any
    validate_history: Any
    validate_repo_finding_freshness: Any
    validate_repo_partial_retry: Any
    validate_review_deferral: Any
    validate_store_roots: Any


class TransitionEvidenceContext(NamedTuple):
    accepting: Any
    amendment_path: Any
    before: Any
    binding_recheck: Any
    budget_limit: Any
    changed: Any
    contract_path: Any
    data: Any
    deferring: Any
    directory: Any
    events: Any
    final: Any
    identity_correction: Any
    inherited_seals: Any
    initial: Any
    initial_path: Any
    is_grant_transition: Any
    lineage: Any
    names: Any
    pending: Any
    policy: Any
    previous: Any
    recovery_anchor: Any
    recovery_path: Any
    repo: Any
    request: Any
    scope: Any
    sealed: Any
    sliced: Any
    source_path: Any
    status: Any
    value: Any


def validate_transition_evidence(context, *, access):
    """Validate state-specific evidence and update the prospective transition."""
    accepting = context.accepting
    amendment_path = context.amendment_path
    before = context.before
    binding_recheck = context.binding_recheck
    budget_limit = context.budget_limit
    changed = context.changed
    contract_path = context.contract_path
    data = context.data
    deferring = context.deferring
    directory = context.directory
    events = context.events
    final = context.final
    identity_correction = context.identity_correction
    inherited_seals = context.inherited_seals
    initial = context.initial
    initial_path = context.initial_path
    is_grant_transition = context.is_grant_transition
    lineage = context.lineage
    names = context.names
    pending = context.pending
    policy = context.policy
    previous = context.previous
    recovery_anchor = context.recovery_anchor
    recovery_path = context.recovery_path
    repo = context.repo
    request = context.request
    scope = context.scope
    sealed = context.sealed
    sliced = context.sliced
    source_path = context.source_path
    status = context.status
    value = context.value
    EDITS = access.EDITS
    TERMINAL = access.TERMINAL
    absolute_file = access.absolute_file
    applied_findings = access.applied_findings
    assessment = access.assessment
    author_identity_recovery = access.author_identity_recovery
    bound = access.bound
    capsule_handoff = access.capsule_handoff
    check_seals = access.check_seals
    check_set = access.check_set
    check_slice_delivery = access.check_slice_delivery
    checked_slice_schedule = access.checked_slice_schedule
    deliverable_binding = access.deliverable_binding
    gate_failure_proof = access.gate_failure_proof
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    has_bound_pre_review = access.has_bound_pre_review
    history = access.history
    match_delivery_reference = access.match_delivery_reference
    matrix = access.matrix
    phase_binding_recovery = access.phase_binding_recovery
    preflight = access.preflight
    prepare_slice_gate = access.prepare_slice_gate
    recheck_pre_review = access.recheck_pre_review
    repair_phase = access.repair_phase
    repo_edits = access.repo_edits
    require = access.require
    review = access.review
    review_source_matches = access.review_source_matches
    state = access.state
    successor_review_base = access.successor_review_base
    successor_review_packet = access.successor_review_packet
    validate_repo_finding_freshness = access.validate_repo_finding_freshness
    validate_repo_partial_retry = access.validate_repo_partial_retry
    validate_store_roots = access.validate_store_roots
    if status == "initialized":
        require(not events and not changed, "Initialization must precede implementation")
        validate_store_roots(value)
        if sliced and has_bound_pre_review(value, repo):
            checked_slice_schedule(value, repo, value["slice_schedules"][repo]["path"])
    if status in {"ready", "preflight-blocked"}:
        require(state.same_source(final, initial, names.read_excludes), "Preflight must precede source edits")
        pre, paths = preflight(value, repo, request.get("preflight_path"), initial)
        require((pre["status"] == "passed") == (status == "ready"), "Wrong preflight transition")
        sealed += paths
    if sliced and status in {"implemented", "pre-review-passed"}:
        gate_path = request.get("slice_gate_path", previous.get("slice_gate_path"))
        gate = guarded_load(absolute_file(gate_path, value), value)
        bound(value, repo, gate)
        require(gate.get("source_fingerprint") == final["fingerprint"],
                "Slice gate is stale; re-run slice-gate after any slice edit")
        check_seals(gate["artifact_hashes"], value)
        if value.get("_amendment"):
            require(gate.get("amendment_sha256") == value["_amendment"]["sha256"]
                    and gate.get("artifact_hashes", {}).get(value["_amendment"]["path"])
                    == value["_amendment"]["sha256"], "Slice gate predates amendment")
        sealed.append(gate_path)
        data["slice_gate_path"] = gate_path
        if status == "implemented":
            require(request.get("slice_authors") == gate["slice_authors"],
                    "slice_authors must equal the authors recorded by the accepted slices")
            sealed += check_slice_delivery(value, repo, gate_path)
        if recovery_anchor and recovery_anchor.get("slice_repair_recovery_path") and status == "pre-review-passed":
            if gate_path != recovery_anchor["slice_gate_path"]:
                schedule = value["slice_schedules"][repo]["path"]
                expected_gate = prepare_slice_gate(
                    contract_path, repo, schedule, initial_path, source_path, amendment_path)
                require(gate == expected_gate, "Replacement slice gate must certify current acceptance")
            for identifier, expected in gate["slices"].items():
                slice_events = history(directory / "slices" / identifier, value)
                require(slice_events and slice_events[-1][2]["status"] == "accepted"
                        and guarded_sha(slice_events[-1][1], value) == expected,
                        f"Slice {identifier} changed after the recovery gate. Run slice-gate again")
    if status == "implemented":
        if policy and not value.get("from_review"):
            state.text(request.get("original_agent_id"), "original implementer agent ID")
        if before == "preflight-blocked":
            auth = guarded_load(absolute_file(request.get("code_only_authorization"), value), value)
            bound(value, repo, auth)
            state.text(auth.get("user_authorization"), "explicit code-only authorization")
            data["code_only"] = True
            sealed.append(request["code_only_authorization"])
        sealed += matrix(value, repo, request.get("matrix_path"), final)
    if binding_recheck:
        for key in ("deliverable_manifest_path", "pre_review_evidence_paths", "review_fingerprint",
                    "gate_evidence_paths", "assessment_path", "deferred_finding_ids", "review_deferral_paths"):
            data.pop(key, None)
    elif status == "edited-unverified":
        edit_context = repo_edits.RepoEditContext(
            contract_path=contract_path,
            value=value,
            repo=repo,
            request=request,
            events=events,
            previous=previous,
            final=final,
            data=data,
            budget_limit=budget_limit,
            lineage=lineage,
            pending=pending)
        edit_access = repo_edits.RepoEditAccess(
            require=require,
            validate_repo_partial_retry=validate_repo_partial_retry,
            phase_binding_recovery=phase_binding_recovery,
            author_identity_recovery=author_identity_recovery,
            repair_phase=repair_phase,
            capsule_handoff=capsule_handoff,
            applied_findings=applied_findings,
            sha=lambda path: guarded_sha(path, value),
            absolute_file=absolute_file,
            validate_repo_finding_freshness=validate_repo_finding_freshness,
            gate_failure_proof=gate_failure_proof)
        edit_seals, recovery_path = repo_edits.apply_edit_transition(edit_context, access=edit_access,
                                                                     edit_actions=EDITS)
        sealed += edit_seals
    delivery = None
    if status == "pre-review-passed":
        check_paths = request.get("pre_review_evidence_paths")
        if recovery_anchor and isinstance(check_paths, list):
            require(not {guarded_sha(absolute_file(path, value), value) for path in check_paths}
                    & set(inherited_seals.values()),
                    "Slice repair recovery requires fresh repo pre-review check evidence")
        sealed += matrix(value, repo, request.get("matrix_path", previous.get("matrix_path")), final)
        delivery, paths = deliverable_binding(value, repo, data.get("deliverable_manifest_path"))
        sealed += paths
        sealed += check_slice_delivery(value, repo, data.get("slice_gate_path"), data.get("deliverable_manifest_path"))
        sealed += check_set(value, repo, "pre_review_checks", check_paths, final, delivery=delivery)
    if status in {"needs-fix", "reviewed"} and not is_grant_transition and not identity_correction and not deferring:
        data.pop("deferred_finding_ids", None)
        data.pop("review_deferral_paths", None)
        if recovery_anchor:
            require(guarded_sha(absolute_file(request.get("review_path"), value), value) not in inherited_seals.values(),
                    "Slice repair recovery needs a fresh independent repo review")
        delivery, paths = deliverable_binding(value, repo, previous.get("deliverable_manifest_path"))
        sealed += paths + recheck_pre_review(value, repo, previous, final, delivery)
        sealed += check_slice_delivery(value, repo, data.get("slice_gate_path"), data.get("deliverable_manifest_path"))
        prior_paths = [e[2]["review_path"] for e in events
                       if e[2]["status"] in {"needs-fix", "reviewed"} and not e[2].get("budget_grant_applied")
                       and not e[2].get("deferral_applied") and not e[2].get("fix_requirement_amendment_applied")]
        sealed += successor_review_base(value, repo, contract_path, scope, data.get("baseline_dir"))
        result, paths = review(value, repo, request.get("review_path"), final, scope, prior_paths,
                               guarded_resolve(Path(contract_path).parent, value), previous.get("artifact_hashes", {}))
        if value.get("original_review_base", {}).get("repo") == repo:
            sealed += successor_review_packet(value, repo, contract_path, scope, data["baseline_dir"], final, result)
        if delivery is not None:
            match_delivery_reference(result, delivery)
        require(result["round"] == data["latest_review_round"] + 1, "Review rounds must increase by one")
        require(bool(result["findings"]) == (status == "needs-fix"), "Findings/status mismatch")
        data["latest_review_round"] = result["round"]
        data["review_fingerprint"] = final["fingerprint"]
        sealed += paths
    if status in {"gates-passed", "verified"} or (accepting and has_bound_pre_review(value, repo)):
        delivery, paths = deliverable_binding(value, repo, previous.get("deliverable_manifest_path"))
        sealed += paths + recheck_pre_review(value, repo, previous, final, delivery)
        sealed += check_slice_delivery(value, repo, data.get("slice_gate_path"), data.get("deliverable_manifest_path"))
        require(review_source_matches(value, repo, previous, events, final), "Review is stale")
        accepted_review = guarded_load(absolute_file(data["review_path"], value), value)
        if delivery is not None:
            match_delivery_reference(accepted_review, delivery)
        require(not accepted_review["findings"] or data.get("review_acceptance_path") or
                {f["id"] for f in accepted_review["findings"]} == set(data.get("deferred_finding_ids", [])),
                "Review has open findings")
        if not accepting:
            sealed += check_set(value, repo, "required_gates", data.get("gate_evidence_paths"), final, delivery=delivery)
    if status == "verified":
        require(not data.get("code_only"), "Code-only authorization cannot certify completion")
        sealed += assessment(value, repo, request.get("assessment_path", data.get("assessment_path")), final, initial,
                             delivery=delivery)
    if status in TERMINAL:
        state.text(request.get("reason"), "blocker/handoff reason")
    return sealed, delivery, recovery_path


def transition(contract_path, repo, request_path, out, *, access):
    GateFixLineage = access.GateFixLineage
    REVIEW_FIX_BUDGET = access.REVIEW_FIX_BUDGET
    TERMINAL = access.TERMINAL
    TRANSITIONS = access.TRANSITIONS
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    accept_review_findings = access.accept_review_findings
    apply_budget_grant = access.apply_budget_grant
    bound = access.bound
    budget_continuity = access.budget_continuity
    check_event_seals = access.check_event_seals
    check_gate_sources_current = access.check_gate_sources_current
    check_related_budgets = access.check_related_budgets
    check_seals = access.check_seals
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
    manifest = access.manifest
    pending_repo_recovery = access.pending_repo_recovery
    prior_lifecycle_event = access.prior_lifecycle_event
    read_policy = access.read_policy
    repo_read_excludes = access.repo_read_excludes
    require = access.require
    require_unreserved = access.require_unreserved
    requirement_amendment = access.requirement_amendment
    review_budget = access.review_budget
    scope_amendment = access.scope_amendment
    scope_input = access.scope_input
    slice_repair_recovery = access.slice_repair_recovery
    slicer = access.slicer
    source_names = access.source_names
    stale_binding = access.stale_binding
    state = access.state
    successor_review_base = access.successor_review_base
    transition_inputs = access.transition_inputs
    validate_history = access.validate_history
    validate_repo_partial_retry = access.validate_repo_partial_retry
    validate_review_deferral = access.validate_review_deferral
    value = contract(contract_path)
    slicer.require_setup(state, Path(contract_path), value, read_policy(value))
    require_unreserved(value, contract_path, repo)
    require(repo in value["repos"], "Unknown transition repo")
    check_related_budgets(value, repo, contract_path)
    directory = Path(contract_path).parent / repo
    pinned_directory = guarded_resolve(Path(contract_path).parent, value) / repo
    events = [(number, directory / path.name, event)
              for number, path, event in guarded_history(pinned_directory, value, pinned=True)]
    previous = events[-1][2] if events else {}
    inherited_seals = {}
    for _, path, event in events:
        bound(value, repo, event)
        check_event_seals(value, repo, event, inherited_seals)
        inherited_seals = event.get("artifact_hashes", {})
    lineage = GateFixLineage(value, repo)
    budget_limit, applied_grants = review_budget(events, contract_path, value, repo, gate_lineage=lineage)
    request = guarded_load(absolute_file(request_path, value), value)
    require(isinstance(request, dict), "Transition request must be an object")
    pending = pending_repo_recovery(contract_path, value, repo, events)
    inputs = transition_inputs.validate_transition_input(
        contract_path, value, repo, previous, request, pending, require=require,
        has_bound_pre_review=has_bound_pre_review, stale_binding=stale_binding, validate_history=validate_history)
    status = inputs.status
    before = inputs.previous_status
    binding_recheck = inputs.binding_recheck
    sliced = inputs.sliced
    recovery_path = inputs.recovery_path
    policy = inputs.repair_phase_required
    source_anchor = next((event for _, _, event in reversed(events)
                          if event["status"] in {"implemented", "edited-unverified"}), None)
    recovery_anchor = (source_anchor if source_anchor and
                       (source_anchor.get("slice_repair_recovery_path") or
                        source_anchor.get("repo_repair_recovery_path")) else None)
    requirement_amendment_path = request.get("amendment_path")
    is_requirement_amendment = ("amendment_path" in request
                                and requirement_amendment_path != previous.get("amendment_path"))
    if "amendment_path" in request:
        require(before == status and status in {"ready", "blocked"},
                "Amendment registration requires an unchanged ready or blocked state")
        require(is_requirement_amendment, "Amendment registration must present a new amendment_path")
        require(set(request) <= {"status", "source_manifest", "scope_path", "source_scope_path", "baseline_dir",
                                 "preflight_path", "amendment_path", "reason"},
                "Amendment cannot change lifecycle fields")
        for field in ("scope_path", "source_scope_path", "baseline_dir", "preflight_path"):
            require(request.get(field, previous.get(field)) == previous.get(field),
                    "Amendment cannot change " + field)
        applied = requirement_amendment(value, contract_path, requirement_amendment_path, events[-1][1])
        change = applied["changes"][0]
        item = next(c for c in value["criteria"] if c["id"] == change["criterion_id"])
        item["requirement"] = change["new_requirement"]
        item["verification"] = change["new_verification"]
        if "new_environment" in change:
            item["environment"] = change["new_environment"]
        if "new_data_scope" in change:
            item["data_scope"] = change["new_data_scope"]
        value.setdefault("_amendments", []).append({"path": requirement_amendment_path,
                                                    "sha256": guarded_sha(requirement_amendment_path, value),
                                                    "criterion_id": change["criterion_id"]})
        value["_amendment"] = value["_amendments"][-1]
    grant_path = request.get("budget_grant_path")
    identity_correction = request.get("author_identity_recovery_path") is not None
    is_grant_transition = grant_path is not None
    valid_grant_transition = (is_grant_transition and (
        (before in {"needs-fix", "reviewed", "reviewed-with-findings", "gates-passed", "verified"} and status == before) or
        (before == "capped" and len(events) >= 2 and status == prior_lifecycle_event(events)[2].get("status"))))
    gate_correction = before == "gates-passed" and status == "gates-passed" and not is_grant_transition
    if gate_correction:
        state.text(request.get("gate_correction_reason"), "gate correction reason")
        require(request.get("gate_evidence_paths") and
                request["gate_evidence_paths"] != previous.get("gate_evidence_paths"),
                "Gate correction needs replacement evidence")
        require(not {"matrix_path", "assessment_path", "pre_review_evidence_paths"} & set(request),
                "Gate correction cannot replace other evidence")
    else:
        require("gate_correction_reason" not in request, "Gate correction reason requires gate correction")
    accepting = before == "capped" and status == "reviewed-with-findings"
    deferring = "review_deferral_path" in request
    if deferring:
        require(before == "needs-fix" and status in {"needs-fix", "reviewed-with-findings"}
                and not is_grant_transition, "Deferral requires a current needs-fix review")
        require(set(request) <= {"status", "source_manifest", "scope_path", "baseline_dir", "review_deferral_path"},
                "Deferral cannot change lifecycle context")
    require("review_acceptance_path" not in request or accepting, "Unexpected acceptance path")
    require(deferring or gate_correction or valid_grant_transition or accepting or is_requirement_amendment or identity_correction or binding_recheck
            or status in TERMINAL
            or status in TRANSITIONS.get(before, set()),
            f"Illegal transition: {before} -> {status}")
    require(not identity_correction or before == "needs-fix" and not is_grant_transition
            and request.get("action") == "review-fix"
            and not {"review_path", "capsule_handoff", "gate_evidence_paths", "assessment_path"} & set(request),
            "Author-identity recovery cannot modify review, source, or grant context")
    require(before != "capped" or valid_grant_transition or accepting,
            "Exhausted run needs an explicit user-approved budget grant")
    require(not is_grant_transition or status not in TERMINAL,
            "Grant application must resume a concrete review/plan-gap state")
    require(before is not None or status == "initialized", "Run must be initialized first")
    if before == "ready" and status == "pre-review-passed":
        require(value.get("from_review") is True, "Implementation must precede pre-review")
    expected_out = directory / f"state-{len(events) + 1}.json"
    output = pinned_directory / expected_out.name
    require(guarded_resolve(Path(out).absolute(), value) == output, "Transition output must be next immutable state")
    scope_path = request.get("scope_path", previous.get("scope_path"))
    scope = scope_input(scope_path, value)
    journal = None
    journal_baseline = request.get("baseline_dir", previous.get("baseline_dir"))
    if previous.get("baseline_dir"):
        require(isinstance(journal_baseline, str) and Path(journal_baseline).is_absolute()
                and guarded_resolve(Path(journal_baseline), value) ==
                guarded_resolve(Path(previous["baseline_dir"]), value),
                "Cannot remove or replace first-touch baseline")
    if journal_baseline:
        policies = read_policy(value)
        journal_scope = guarded_resolve(Path(scope_path).absolute(), value)
        journal_root = guarded_resolve(Path(value["repo_paths"][repo]).absolute(), value)
        journal_baseline = guarded_resolve(Path(journal_baseline).absolute(), value)
        registry = pinned_directory / "scope-journals" / ("repo-" + state.digest(str(journal_scope)) + ".json")
        registry = state.guard_excluded_paths(registry, policies, pinned=True)
        if state.guarded_exists(registry, policies):
            binding = state.touched_scope.load_json(state, registry, policies)
            require(isinstance(binding, dict) and binding.get("scope_file") == str(journal_scope)
                    and binding.get("baseline") == str(journal_baseline) and binding.get("root") == str(journal_root),
                    "Repository touched journal binding differs")
            journal_scope = guarded_resolve(Path(binding["touched"]).absolute(), value)
        journal_exact = journal_scope == guarded_resolve(Path(scope_path).absolute(), value)
        journal = state.touched_scope.read(state, journal_scope, repo, journal_root, journal_baseline, policies)
        if state.guarded_exists(registry, policies):
            require(journal is not None, "Missing repository touched journal")
        if journal:
            observed = state.touched_scope.observations(state, journal, journal_root, journal_baseline, policies)
            journal_names = source_names(value, repo)
            expected = journal_names.keys(journal["initial"] | journal["confirmed"])
            require((journal_names.keys(scope) == expected if journal_exact else expected <= journal_names.keys(scope)),
                    "Touched scope differs from confirmed changes; run scope-check")
            require(journal_names.keys(observed) <= journal_names.keys(journal["confirmed"] | journal["initial"]),
                    "Prepared source changed without scope-check")
        for touched_path, tracked in state.touched_scope.repository_journals(
                state, pinned_directory / "scope-journals", repo, journal_root, journal_baseline, policies):
            tracked_names = source_names(value, repo)
            expected = tracked_names.keys(tracked["initial"] | tracked["confirmed"])
            observed = state.touched_scope.observations(state, tracked, journal_root, journal_baseline, policies)
            require(tracked_names.keys(scope_input(touched_path, value)) == expected
                    and expected <= tracked_names.keys(scope) and tracked_names.keys(observed) <= expected,
                    "Repository scope omits confirmed or pending changes; run scope-check")
    else:
        state.touched_scope.repository_journals(
            state, pinned_directory / "scope-journals", repo,
            guarded_resolve(Path(value["repo_paths"][repo]).absolute(), value), None, read_policy(value))
    source_path = request.get("source_manifest")
    exclusions = previous.get("excludes", request.get("excludes", []))
    dependency_scope_path = request.get("source_scope_path", previous.get("source_scope_path", scope_path))
    dependency_scope = scope_input(dependency_scope_path, value)
    if request.get("repo_repair_recovery_path"):
        require(set(request) <= {"status", "action", "source_manifest", "scope_path", "source_scope_path",
                                 "baseline_dir", "repair_phase_id", "repo_repair_recovery_path", "applied_path",
                                 "capsule_handoff"}, "Repo partial repair cannot change lifecycle context")
        require(scope_path == previous.get("scope_path") and scope == previous.get("scope")
                and dependency_scope_path == previous.get("source_scope_path", previous.get("scope_path"))
                and dependency_scope == previous.get("source_scope", previous.get("scope"))
                and request.get("baseline_dir", previous.get("baseline_dir")) == previous.get("baseline_dir"),
                "Repo partial repair cannot change scope or baseline")
    require(set(previous.get("scope", [])) <= set(scope), "Touched scope must not shrink")
    final = fresh(value, repo, source_path, sorted(set(scope) | set(dependency_scope)), exclusions)
    if deferring:
        require(scope == previous["scope"] and dependency_scope == previous["source_scope"]
                and request.get("baseline_dir", previous.get("baseline_dir")) == previous.get("baseline_dir"),
                "Deferral cannot change scope or baseline")
        deferral_path, deferral = validate_review_deferral(contract_path, value, repo, events,
                                                            request["review_deferral_path"], final)
        deferred_ids = sorted([*previous.get("deferred_finding_ids", []), deferral["finding_id"]])
        review_ids = {finding["id"] for finding in guarded_load(previous["review_path"], value)["findings"]}
        require((set(deferred_ids) == review_ids) == (status == "reviewed-with-findings"),
                "Deferral status does not match remaining findings")
    if binding_recheck:
        require(scope == previous["scope"] and dependency_scope == previous["source_scope"]
                and state.same_source(final, event_manifest(value, repo, previous), repo_read_excludes(value, repo)),
                "Binding recheck cannot change repository source")
    if sliced and before == "needs-fix" and status in {"reviewed", "capped"}:
        previous_source = event_manifest(value, repo, previous)
        require(state.same_source(final, previous_source, value.get("read_excludes", {}).get(repo, [])),
                "Repo source changed since needs-fix. Record the repair or use slice repair recovery before continuing")
    if accepting:
        require(set(request) <= {"status", "source_manifest", "scope_path", "baseline_dir", "review_acceptance_path"},
                "Acceptance cannot change lifecycle context")
        require(scope == previous["scope"] and request.get("baseline_dir", previous.get("baseline_dir")) == previous.get("baseline_dir"),
                "Acceptance cannot change scope or baseline")
        acceptance_path = accept_review_findings(contract_path, value, repo, events, request, final)
    initial_path = previous.get("initial_manifest", source_path)
    initial = manifest(value, repo, initial_path)
    names = source_names(value, repo)
    if before == "needs-fix" and status == "blocked":
        additions = names.keys(scope) - names.keys(previous.get("scope", []))
        observed = names.changed(event_manifest(value, repo, previous), final, missing=state.MISSING)
        confirmed = names.keys(journal["confirmed"]) if journal else set()
        require(additions <= observed | confirmed, "Blocked scope includes unconfirmed paths")
    review_base_seals = []
    if (value.get("original_review_base", {}).get("repo") == repo
            and (status == "initialized" or (events and set(scope) - set(events[0][2].get("scope", []))))):
        review_base_seals = successor_review_base(value, repo, contract_path, scope,
                                                  request.get("baseline_dir", previous.get("baseline_dir")),
                                                  startup=initial)
    if previous.get("scope_amendment_path"):
        require(request.get("scope_amendment_path", previous["scope_amendment_path"]) ==
                previous["scope_amendment_path"], "Cannot remove or replace scope amendment")
    amendment_path = request.get("scope_amendment_path", previous.get("scope_amendment_path"))
    amendment_seals = []
    if amendment_path:
        require(repo in value.get("slice_schedules", {}), "Scope amendment requires sliced repo")
        if previous.get("scope_amendment_path"):
            require(amendment_path == previous["scope_amendment_path"], "Cannot replace scope amendment")
        additions, amendment_seals = scope_amendment(contract_path, value, repo, amendment_path, events, initial)
        anchor = guarded_load(guarded_load(amendment_path, value)["previous_state_path"], value)
        require(set(scope) == set(anchor["scope"]) | set(additions), "Scope differs from approved amendment")
        require(dependency_scope == anchor["source_scope"] and exclusions == anchor["excludes"],
                "Scope amendment cannot change dependencies or exclusions")
        if not previous.get("scope_amendment_path"):
            require(events[-1][2]["status"] == "reviewed" and status == "edited-unverified" and
                    request.get("action") == "plan-gap", "Scope amendment requires reviewed plan-gap repair")
            require(str(events[-1][1]) == guarded_load(amendment_path, value)["previous_state_path"],
                    "Scope amendment anchor is not current")
            before_amendment = manifest(value, repo, anchor["source_manifest"])
            delta_paths = names.changed(before_amendment, final)
            require(delta_paths <= names.keys(additions), "Scope amendment changed unapproved source")
            gate_path = absolute_file(request.get("slice_gate_path"), value)
            gate = guarded_load(gate_path, value)
            bound(value, repo, gate)
            check_seals(gate["artifact_hashes"], value)
            require(gate.get("source_fingerprint") == final["fingerprint"] and
                    gate.get("scope_amendment_path") == str(amendment_path),
                    "Scope amendment needs its current slice gate")
            amendment_seals.append(str(gate_path))
    elif repo in value.get("slice_schedules", {}) and before in {"implemented", "pre-review-passed", "needs-fix", "reviewed", "gates-passed", "verified"}:
        require(set(scope) == set(previous["scope"]), "Sliced repo scope expansion requires amendment")
    changed = names.changed(initial, final)
    if not recovery_path:
        require(changed <= names.keys(scope), "Changes outside touched scope; resolve ownership first")
    if policy or recovery_anchor:
        certification = {"pre-review-passed", "needs-fix", "reviewed", "gates-passed", "verified"}
        if status == "implemented":
            require(not source_anchor and not any(event["status"] in certification for _, _, event in events),
                    "Source repairs cannot restart implementation; record edited-unverified")
        if status in certification:
            # A blocker/handoff may truthfully capture partially edited source, but must not
            # silently make that source the accepted implementation on unblock. Only initial
            # implementation or an explicitly recorded repair can advance this version anchor.
            anchor = event_manifest(value, repo, source_anchor) if source_anchor else initial
            require(state.same_source(final, anchor, names.read_excludes),
                    "Source changed without recorded repair; record edited-unverified with repair_phase_id "
                    "(or explicit from-review author_handoff)")
    sealed = [contract_path, source_path, request_path, *amendment_seals, *review_base_seals]
    if accepting:
        sealed.append(acceptance_path)
    if deferring:
        sealed.append(deferral_path)
    for applied in value.get("_amendments", []):
        sealed.append(applied["path"])
    if events:
        sealed.append(str(events[-1][1]))
    if value["workflow"] == "ship":
        sealed.append(value["approved_snapshot"])
    data = {**previous, **request, "schema_version": VERSION, "run_id": value["run_id"],
            "repo": repo, "sequence": len(events) + 1, "at": datetime.now(timezone.utc).isoformat(),
            "initial_manifest": initial_path, "scope_path": scope_path, "scope": scope,
            "source_scope_path": dependency_scope_path, "source_scope": dependency_scope,
            "excludes": exclusions, "source_fingerprint": final["fingerprint"]}
    if "repo_repair_recovery_path" not in request:
        data.pop("repo_repair_recovery_path", None)
    data.pop("fix_requirement_amendment_applied", None)
    data.pop("amendment_applied", None)
    if is_requirement_amendment:
        require(final["fingerprint"] == previous["source_fingerprint"] and scope == previous["scope"],
                "Amendment cannot change source or scope")
        data["amendment_path"] = requirement_amendment_path
        data["amendment_sha256"] = guarded_sha(requirement_amendment_path, value)
        data["amendment_applied"] = True
    data.pop("budget_grant", None)
    data.pop("budget_grant_applied", None)
    data.pop("deferral_applied", None)
    data.pop("review_deferral_path", None)
    if deferring:
        data["deferral_applied"] = True
        data["deferred_finding_ids"] = deferred_ids
        data["review_deferral_paths"] = [*previous.get("review_deferral_paths", []), deferral_path]
    data.pop("slice_repair_recovery_path", None)
    if recovery_path:
        require(scope == previous["scope"] and dependency_scope == previous["source_scope"],
                "Slice repair recovery requires the recorded repo and dependency scope")
        references, recovery_seals = slice_repair_recovery(
            contract_path, value, repo, events, recovery_path, source_path, final)
        require(changed <= names.keys(scope), "Changes outside touched scope; resolve ownership first")
        data["slice_repair_recovery_path"] = recovery_path
        data["slice_gate_path"] = references["slice_gate"]
        data["applied_path"] = references["applied"]
        sealed += recovery_seals
    if is_grant_transition:
        target, grant_summary = apply_budget_grant(
            contract_path, value, repo, request, events, previous, data, recovery_path, gate_lineage=lineage)
        require(status == target, "Grant transition status changed during validation")
        continuity = budget_continuity(value, repo, contract_path)
        base_limit = (continuity["effective_limit"] - continuity["used_passes"]) if continuity else REVIEW_FIX_BUDGET
        budget_limit = max(0, base_limit
                           + sum(item["additional_passes"] for item in applied_grants)
                           + grant_summary["additional_passes"]
                           - grant_summary.get("historical_used_passes", 0))
        applied_grants = [*applied_grants, grant_summary]
        data["budget_grant"] = grant_summary
        data["budget_grant_applied"] = True
        sealed.append(grant_path)
    data["review_fix_limit"] = budget_limit
    data["review_fix_grants"] = applied_grants
    data.pop("budget_grant_path", None)
    # Counters are derived from history, never accepted from caller input.
    # Set only once an implementer exists; earlier events must not carry a null author.
    current_author = previous.get("current_author_agent_id") or data.get("original_agent_id")
    if current_author:
        data["current_author_agent_id"] = current_author
    for key in ("review_fix_count", "gate_fix_count", "latest_review_round"):
        data[key] = previous.get(key, 0)
    if changed and not value.get("from_review"):
        baseline_dir = data.get("baseline_dir")
        require(isinstance(baseline_dir, str) and Path(baseline_dir).is_absolute(), "Missing first-touch baseline directory")
        state.delta(value["repo_paths"][repo], baseline_dir, scope)
        if value.get("original_review_base", {}).get("repo") == repo:
            sealed += successor_review_base(value, repo, contract_path, scope, baseline_dir)
            review_initial = manifest(value, repo, value["original_review_base"]["initial_manifest"])
        else:
            review_initial = initial
        initial_files = names.files(review_initial["files"])
        guard = lambda item: state.guard_excluded_paths(Path(item).absolute(), read_policy(value),
                                                        pinned=bool(read_policy(value)))
        baseline_root = guarded_resolve(Path(value["repo_paths"][repo]).absolute(), value)
        baseline_directory = guarded_resolve(Path(baseline_dir).absolute(), value)
        for path in changed & names.keys(scope):
            record = state.baseline_record(baseline_root, baseline_directory, path, guard=guard,
                                           pinned=bool(read_policy(value)))
            require(record is not None and record["state"] == initial_files.get(names.key(path), state.MISSING),
                    "First-touch baseline differs from run start; resolve concurrent edits")
    context = TransitionEvidenceContext(
        accepting=accepting,
        amendment_path=amendment_path,
        before=before,
        binding_recheck=binding_recheck,
        budget_limit=budget_limit,
        changed=changed,
        contract_path=contract_path,
        data=data,
        deferring=deferring,
        directory=directory,
        events=events,
        final=final,
        identity_correction=identity_correction,
        inherited_seals=inherited_seals,
        initial=initial,
        initial_path=initial_path,
        is_grant_transition=is_grant_transition,
        lineage=lineage,
        names=names,
        pending=pending,
        policy=policy,
        previous=previous,
        recovery_anchor=recovery_anchor,
        recovery_path=recovery_path,
        repo=repo,
        request=request,
        scope=scope,
        sealed=sealed,
        sliced=sliced,
        source_path=source_path,
        status=status,
        value=value,
    )
    sealed, delivery, recovery_path = validate_transition_evidence(context, access=access)

    data["gate_fix_budget"] = lineage.summary(data["gate_fix_count"])
    data["gate_fix_sources_sha256"] = lineage.source_hash()
    data["artifact_hashes"] = extend_seals(value, previous, sealed, delivery)
    if request.get("repo_repair_recovery_path"):
        paths, author, _ = validate_repo_partial_retry(contract_path, value, repo, events,
                                                       request["repo_repair_recovery_path"],
                                                       request["repair_phase_id"], final, request.get("applied_path"))
        require(author == data["current_author_agent_id"] and all(
            data["artifact_hashes"].get(p) == guarded_sha(p, value) for p in paths),
            "Repo partial repair artifacts changed during transition")
        fresh(value, repo, source_path, sorted(set(scope) | set(dependency_scope)), exclusions)
    if recovery_path:
        fresh(value, repo, source_path, sorted(set(scope) | set(dependency_scope)), exclusions)
    # Scope is intentionally mutable; the event captures its values, not a mutable-file seal.
    check_gate_sources_current(lineage.cache)
    if is_grant_transition:
        validate_history(contract_path, repo, _candidate=(data["sequence"], expected_out, data))
    if journal:
        latest_journal = state.touched_scope.read(state, journal_scope, repo, journal_root, journal_baseline, policies)
        require(latest_journal is not None, "Touched journal is missing")
        observed = state.touched_scope.observations(state, latest_journal, journal_root, journal_baseline, policies)
        expected = names.keys(latest_journal["initial"] | latest_journal["confirmed"])
        require(names.keys(scope_input(scope_path, value)) == names.keys(scope)
                and (names.keys(scope) == expected if journal_exact else expected <= names.keys(scope))
                and names.keys(observed) <= names.keys(latest_journal["initial"] | latest_journal["confirmed"]),
                "Touched scope changed during transition")
        fresh(value, repo, source_path, sorted(set(scope) | set(dependency_scope)), exclusions)
    if journal_baseline:
        tracked_journals = state.touched_scope.repository_journals(
            state, pinned_directory / "scope-journals", repo, journal_root, journal_baseline, policies)
        for touched_path, tracked in tracked_journals:
            expected = names.keys(tracked["initial"] | tracked["confirmed"])
            observed = state.touched_scope.observations(state, tracked, journal_root, journal_baseline, policies)
            require(names.keys(scope_input(touched_path, value)) == expected and expected <= names.keys(scope)
                    and names.keys(observed) <= expected, "Repository touched scope changed during transition")
        if tracked_journals and not journal:
            require(names.keys(scope_input(scope_path, value)) == names.keys(scope),
                    "Repository scope changed during transition")
            fresh(value, repo, source_path, sorted(set(scope) | set(dependency_scope)), exclusions)
    state.write_once(output, data, pinned=True)
    return data
