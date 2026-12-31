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
    agent_repair_proof: Any
    agent_gate_repair_proof: Any
    agent_matrix_refresh_proof: Any
    amendment_recheck_gap: Any
    git_adoption_proof: Any
    git_worktree_inventory_validate: Any
    git_worktree_inventory_capture: Any
    git_worktree_inventory_projection: Any
    git_worktree_inventory_classify: Any
    non_git_inventory_validate: Any
    non_git_inventory_capture: Any
    non_git_inventory_unowned: Any
    non_git_inventory_projection: Any
    require_independent_author: Any
    autonomy_scope: Any
    validate_slice_source_scope: Any
    validate_git_slice_baselines: Any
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
    gate_retry_proof: Any
    guarded_load: Any
    guarded_history: Any
    guarded_resolve: Any
    guarded_sha: Any
    has_bound_pre_review: Any
    history: Any
    implementation_proof: Any
    slice_integration_proof: Any
    manifest: Any
    match_delivery_reference: Any
    matrix: Any
    pending_repo_recovery: Any
    pending_slice_repo_recovery: Any
    pending_slice_plan_gap: Any
    pending_slice_failed_check: Any
    phase_binding_recovery: Any
    preflight: Any
    pre_review_retry_proof: Any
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
    slice_plan_gap_recovery: Any
    slice_failed_check_recovery: Any
    slicer: Any
    source_names: Any
    stale_binding: Any
    state: Any
    successor_review_base: Any
    successor_review_packet: Any
    transition_inputs: Any
    validate_history: Any
    validate_repo_finding_freshness: Any
    validate_repo_handoff_consumption: Any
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


def validate_handoff_candidate(value, repo, data, *, access):
    """Require the verified event to seal the handoff's complete current evidence."""
    if not any(item.get("consumer") == repo for item in value.get("repo_handoffs", [])):
        return
    paths = access.validate_repo_handoff_consumption(value, repo, data)
    seals = data.get("artifact_hashes", {})
    access.require(all(seals.get(path) == access.guarded_sha(path, value) for path in paths),
                   "Consumer verified state does not seal its handoff evidence")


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
        descriptor_path = request.get("autonomy_scope_descriptor_path")
        if value.get("telemetry_policy", {}).get("non_git_inventory_required"):
            require(descriptor_path is not None, "Inventory-bound initialization requires an autonomous scope descriptor")
        if descriptor_path is not None:
            expected = Path(contract_path).parent / "inputs" / ("autonomy-scope-" + state.digest(repo) + ".json")
            require(value.get("autonomy") is not None and descriptor_path == str(expected),
                    "Invalid autonomous scope descriptor path")
            descriptor = guarded_load(absolute_file(descriptor_path, value), value)
            access.autonomy_scope.validate(descriptor, value, repo, guarded_sha(contract_path, value), state=state, require=require)
            source_scope = descriptor["source_scope"]
            extension = request.get("slice_source_scope_path")
            if extension is not None:
                source_scope = access.validate_slice_source_scope(contract_path, value, repo, descriptor, extension,
                                                                  final, current=True)
                require(request.get("slice_source_scope_sha256") == guarded_sha(extension, value),
                        "Slice source scope changed during initialization")
                sealed.append(extension)
            git_baselines_path = request.get("git_slice_baselines_path")
            if git_baselines_path is not None:
                require(extension is not None, "Git baselines need their slice initialization proof")
                saved_baselines = access.validate_git_slice_baselines(contract_path, value, repo, descriptor, extension,
                    request["slice_source_scope_sha256"], git_baselines_path, request["git_slice_baselines_sha256"], current=True)
                require(saved_baselines["baseline_dir"] == data["baseline_dir"], "Git baseline directory differs")
                sealed.append(git_baselines_path)
            effective_excludes = descriptor["excludes"]
            inventory_path = request.get("non_git_inventory_path")
            if value.get("telemetry_policy", {}).get("non_git_inventory_required"):
                policies = access.read_policy(value)
                marker = state.guard_excluded_paths(Path(value["repo_paths"][repo]) / ".git", policies, pinned=bool(policies))
                is_git = state.guarded_exists(marker, policies)
                data["source_repository_kind"] = "git" if is_git else "non-git"
                if not is_git:
                    require(request.get("git_worktree_inventory_path") is None,
                            "Non-Git initialization cannot carry a Git inventory")
                    require(isinstance(inventory_path, str), "Non-Git initialization requires a full inventory")
                    inventory = access.non_git_inventory_validate(inventory_path, value, repo, current=True)
                    require(request.get("non_git_inventory_sha256") == inventory["inventory_sha256"]
                            and request.get("baseline_dir") == inventory["baseline_dir"],
                            "Non-Git inventory differs from initialized baselines")
                    access.non_git_inventory_projection(inventory["source"], final, state=state,
                                                        read_excludes=access.repo_read_excludes(value, repo))
                    sealed.append(inventory_path)
                else:
                    require(inventory_path is None, "Git initialization cannot carry a non-Git inventory")
                    git_inventory_path = request.get("git_worktree_inventory_path")
                    if git_inventory_path is not None:
                        require(not sliced, "Git worktree inventory is only used for unsliced authors")
                        git_inventory = access.git_worktree_inventory_validate(git_inventory_path, value, repo, current=True)
                        require(request.get("git_worktree_inventory_sha256") == git_inventory["inventory_sha256"]
                                and request.get("baseline_dir") == git_inventory["baseline_dir"],
                                "Git inventory differs from initialized baselines")
                        effective_excludes = sorted(set(descriptor["excludes"]) | set(git_inventory["reserved_excludes"]))
                        source = git_inventory["source"]
                        names = state.PathNames(source["repo_path"], access.repo_read_excludes(value, repo))
                        full, scoped = names.files(source["files"]), names.files(final["files"])
                        require(source["repo_path"] == final["repo_path"] and source["head"] == final["head"]
                                and all(full.get(key, state.MISSING) == item for key, item in scoped.items()),
                                "Initialized source differs from the Git worktree inventory")
                        sealed.append(git_inventory_path)
            else:
                require(inventory_path is None, "Unexpected non-Git inventory binding")
                require(request.get("git_worktree_inventory_path") is None, "Unexpected Git inventory binding")
            require(sorted(descriptor["scope"]) == sorted(scope)
                    and sorted(source_scope) == sorted(data["source_scope"])
                    and sorted(effective_excludes) == sorted(data["excludes"])
                    and request.get("autonomy_scope_descriptor_sha256") == guarded_sha(descriptor_path, value),
                    "Autonomous scope descriptor differs from the initialized state")
            sealed.append(descriptor_path)
            metadata_path = str(Path(contract_path).parent / "run.json")
            metadata = guarded_load(absolute_file(metadata_path, value), value)
            marker = metadata.get("autonomy_bootstrap_sha256") if isinstance(metadata, dict) else None
            if marker is not None:
                bootstrap_path = str(Path(contract_path).parent / "inputs/autonomy-bootstrap.json")
                require(request.get("autonomy_bootstrap_path") == bootstrap_path
                        and request.get("autonomy_bootstrap_sha256") == marker,
                        "Autonomous bootstrap binding is missing")
                bootstrap = guarded_load(absolute_file(bootstrap_path, value), value)
                access.autonomy_scope.validate_bootstrap(bootstrap, metadata, value, contract_path, repo, descriptor,
                                                        guarded_sha(contract_path, value), state=state, require=require)
                sealed.extend((bootstrap_path, metadata_path))
            else:
                require("autonomy_bootstrap_path" not in request, "Unexpected autonomous bootstrap binding")
        if sliced and has_bound_pre_review(value, repo):
            checked_slice_schedule(value, repo, value["slice_schedules"][repo]["path"])
    if status in {"ready", "preflight-blocked"}:
        if before == "initialized" and previous.get("autonomy_scope_descriptor_path"):
            require(scope == previous.get("scope") and data.get("source_scope") == previous.get("source_scope"),
                    "Initialized autonomous scope changed during preflight")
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
        if (recovery_anchor and (recovery_anchor.get("slice_repair_recovery_path")
                                 or recovery_anchor.get("slice_plan_gap_recovery_path")
                                 or recovery_anchor.get("slice_failed_check_recovery_path")) and status == "pre-review-passed"):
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
        if request.get("implementation_phase_id") is not None or value.get("telemetry_policy", {}).get("agent_implementation_required"):
            require(before == "ready", "Bound implementation requires a ready repository")
            if sliced:
                require(request.get("implementation_phase_id") is None
                        and value.get("telemetry_policy", {}).get("agent_slice_implementation_required"),
                        "Sliced integration requires operation-bound slice authors")
                sealed += access.slice_integration_proof(contract_path, value, repo, {**request, "at": data["at"]})
            else:
                sealed += access.implementation_proof(contract_path, value, repo, events[-1][1], previous,
                                                       {**request, "at": data["at"]}, final)
    if binding_recheck:
        if request.get("action") == "amendment-recheck":
            gap = access.amendment_recheck_gap(contract_path, value, repo, previous, events, as_of=data["at"])
            require(gap["criterion_ids"], "Amendment recheck needs a later approved missing criterion")
            data["amendment_recheck"] = {key: gap[key] for key in
                                         ("assessment_path", "assessment_sha256", "criterion_ids", "amendment_sha256s")}
            sealed += gap["paths"]
        for key in ("deliverable_manifest_path", "pre_review_evidence_paths", "pre_review_retry", "gate_retry", "review_fingerprint",
                    "gate_evidence_paths", "assessment_path", "deferred_finding_ids", "review_deferral_paths"):
            data.pop(key, None)
    elif status == "edited-unverified":
        data.pop("pre_review_retry", None)
        data.pop("gate_retry", None)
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
            gate_failure_proof=gate_failure_proof,
            agent_repair_proof=access.agent_repair_proof,
            agent_gate_repair_proof=access.agent_gate_repair_proof,
            require_independent_author=access.require_independent_author)
        edit_seals, recovery_path = repo_edits.apply_edit_transition(edit_context, access=edit_access,
                                                                     edit_actions=EDITS)
        sealed += edit_seals
    delivery = None
    if status == "pre-review-passed":
        check_paths = request.get("pre_review_evidence_paths")
        if request.get("pre_review_retry") is not None:
            sealed += access.pre_review_retry_proof(contract_path, value, repo, events[-1][1],
                                                     request["pre_review_retry"], check_paths)
        else:
            data.pop("pre_review_retry", None)
        if request.get("matrix_refresh_phase_id") is not None:
            sealed += access.agent_matrix_refresh_proof(contract_path, value, repo, events[-1][1], previous,
                                                         request.get("matrix_path"), request["matrix_refresh_phase_id"], final,
                                                         event_at=data["at"])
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
        data.pop("agent_review_phase_id", None)
        if "agent_review_phase_id" in result:
            data["agent_review_phase_id"] = result["agent_review_phase_id"]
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
            if request.get("gate_retry") is not None:
                sealed += access.gate_retry_proof(contract_path, value, repo, events[-1][1],
                                                   request["gate_retry"], data.get("gate_evidence_paths"))
            else:
                data.pop("gate_retry", None)
    if status == "verified":
        require(not data.get("code_only"), "Code-only authorization cannot certify completion")
        sealed += assessment(value, repo, request.get("assessment_path", data.get("assessment_path")), final, initial,
                             delivery=delivery)
    if status in TERMINAL:
        state.text(request.get("reason"), "blocker/handoff reason")
    return sealed, delivery, recovery_path


def transition(contract_path, repo, request_path, out, *, access, before_link=None):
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
    slice_plan_gap_recovery = access.slice_plan_gap_recovery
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
    failed_reservation = access.pending_slice_failed_check(contract_path, repo)
    if failed_reservation and request.get("status") not in access.TERMINAL:
        candidate_path = request.get("slice_failed_check_recovery_path")
        require(request.get("status") == "edited-unverified" and request.get("action") == "gate-fix"
                and isinstance(candidate_path, str), "A failed-check repair reserves this repository")
        candidate = guarded_load(absolute_file(candidate_path, value), value)
        require(candidate.get("previous_state") == {"path": str(events[-1][1]),
                                                      "sha256": guarded_sha(events[-1][1], value)}
                and candidate.get("reservation") == {"path": failed_reservation["path"],
                                                      "sha256": failed_reservation["sha256"]}
                and previous.get("slice_failed_check_reservation") == failed_reservation["reference"]
                and candidate.get("authorization") == failed_reservation["reference"],
                "Failed-check recovery differs from its reservation")
    slice_reservation = access.pending_slice_repo_recovery(contract_path, repo)
    if slice_reservation:
        recovery_path = request.get("slice_repair_recovery_path")
        require(request.get("status") == "edited-unverified" and request.get("action") == "review-fix"
                and isinstance(recovery_path, str), "A slice repo repair reserves this repository")
        recovery = guarded_load(absolute_file(recovery_path, value), value)
        require(recovery.get("previous_state") == {"path": slice_reservation["record"]["state_path"],
                                                   "sha256": slice_reservation["record"]["state_sha256"]}
                and recovery.get("finding_slices") == slice_reservation["authorization"]["finding_slices"],
                "Repository recovery differs from its reservation")
    gap_reservation = access.pending_slice_plan_gap(contract_path, repo)
    require(sum(bool(item) for item in (slice_reservation, gap_reservation, failed_reservation)) <= 1,
            "Competing slice recovery reservations")
    if gap_reservation:
        gap_path = request.get("slice_plan_gap_recovery_path")
        require(request.get("status") == "edited-unverified" and request.get("action") == "plan-gap"
                and isinstance(gap_path, str), "A slice plan-gap reserves this repository")
        gap_recovery = guarded_load(absolute_file(gap_path, value), value)
        require(gap_recovery.get("previous_state") == {"path": str(events[-1][1]),
                                                        "sha256": guarded_sha(events[-1][1], value)}
                and gap_recovery.get("authorization") == {"path": gap_reservation["record"]["authorization_path"],
                                                            "sha256": gap_reservation["record"]["authorization_sha256"]},
                "Plan-gap recovery differs from its reservation")
    pending = pending_repo_recovery(contract_path, value, repo, events)
    inputs = transition_inputs.validate_transition_input(
        contract_path, value, repo, previous, request, pending, require=require,
        has_bound_pre_review=has_bound_pre_review, stale_binding=stale_binding,
        amendment_recheck_gap=access.amendment_recheck_gap, events=events, validate_history=validate_history)
    status = inputs.status
    before = inputs.previous_status
    binding_recheck = inputs.binding_recheck
    sliced = inputs.sliced
    recovery_path = inputs.recovery_path
    plan_gap_recovery = bool(request.get("slice_plan_gap_recovery_path"))
    failed_check_recovery = bool(request.get("slice_failed_check_recovery_path"))
    if recovery_path and value.get("telemetry_policy", {}).get("agent_repair_required"):
        require(failed_reservation is not None if failed_check_recovery else
                gap_reservation is not None if plan_gap_recovery else slice_reservation is not None,
                "Autonomous slice recovery requires a reserved repo pass")
    policy = inputs.repair_phase_required
    source_anchor = next((event for _, _, event in reversed(events)
                          if event["status"] in {"implemented", "edited-unverified"}), None)
    recovery_anchor = (source_anchor if source_anchor and
                       (source_anchor.get("slice_repair_recovery_path") or source_anchor.get("slice_plan_gap_recovery_path") or
                        source_anchor.get("slice_failed_check_recovery_path") or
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
            or (before in {"implemented", "edited-unverified"} and status == "edited-unverified" and failed_check_recovery)
            or (before in {"implemented", "edited-unverified"} and status == "edited-unverified"
                and request.get("action") == "gate-fix" and request.get("gate_repair_task_path") is not None
                and not value.get("slice_schedules", {}).get(repo) and not value.get("from_review")
                and value.get("telemetry_policy", {}).get("agent_gate_repair_required") is True)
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
    adoption_seals = set()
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
            adoption_seals.update(entry["adoption_path"] for entry in journal["prepared"].values()
                                  if "adoption_path" in entry)
            observed = state.touched_scope.observations(state, journal, journal_root, journal_baseline, policies)
            journal_names = source_names(value, repo)
            expected = journal_names.keys(journal["initial"] | journal["confirmed"])
            require((journal_names.keys(scope) == expected if journal_exact else expected <= journal_names.keys(scope)),
                    "Touched scope differs from confirmed changes; run scope-check")
            require(journal_names.keys(observed) <= journal_names.keys(journal["confirmed"] | journal["initial"]),
                    "Prepared source changed without scope-check")
        for touched_path, tracked in state.touched_scope.repository_journals(
                state, pinned_directory / "scope-journals", repo, journal_root, journal_baseline, policies):
            adoption_seals.update(entry["adoption_path"] for entry in tracked["prepared"].values()
                                  if "adoption_path" in entry)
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
        require(set(scope) == set(previous["scope"]) or
                (recovery_path and (value.get("telemetry_policy", {}).get("agent_repair_required") is True
                                    or plan_gap_recovery and value.get("telemetry_policy", {}).get("agent_plan_gap_required") is True
                                    or failed_check_recovery)),
                "Sliced repo scope expansion requires amendment")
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
    sealed = [contract_path, source_path, request_path, *amendment_seals, *review_base_seals, *sorted(adoption_seals)]
    if slice_reservation:
        sealed.append(slice_reservation["path"])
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
    non_git_observation = None
    git_worktree_observation = None
    git_protected = None
    if events and events[0][2].get("non_git_inventory_path"):
        initial_event = events[0][2]
        inventory_path = initial_event["non_git_inventory_path"]
        require(value.get("telemetry_policy", {}).get("non_git_inventory_required") is True
                and initial_event.get("artifact_hashes", {}).get(inventory_path) == guarded_sha(inventory_path, value)
                and initial_event.get("non_git_inventory_sha256") == guarded_sha(inventory_path, value),
                "Initial non-Git inventory binding changed")
        inventory = access.non_git_inventory_validate(inventory_path, value, repo)
        inventory_names = source_names(value, repo)
        original_files = inventory_names.files(inventory["source"]["files"])
        for adoption_path in sorted(adoption_seals):
            adoption = guarded_load(adoption_path, value)
            require(isinstance(adoption, dict) and set(adoption) == {"schema_version", "repo", "path", "task_path",
                    "task_sha256", "inventory_path", "inventory_sha256", "baseline"}
                    and adoption.get("schema_version") == 1 and adoption.get("repo") == repo
                    and isinstance(adoption.get("path"), str) and isinstance(adoption.get("task_path"), str)
                    and adoption.get("inventory_path") == inventory_path
                    and adoption.get("inventory_sha256") == inventory["inventory_sha256"], "Invalid adoption evidence")
            adopted_path = state.relative_path(adoption["path"])
            task_path = Path(adoption["task_path"])
            baseline = adoption.get("baseline")
            require(task_path.is_absolute() and task_path.is_relative_to(Path(contract_path).parent)
                    and guarded_sha(task_path, value) == adoption.get("task_sha256")
                    and inventory_names.key(adopted_path) in inventory_names.keys(scope)
                    and isinstance(baseline, dict) and isinstance(baseline.get("path"), str)
                    and inventory_names.key(baseline["path"]) == inventory_names.key(adopted_path)
                    and baseline.get("state") == original_files.get(inventory_names.key(adopted_path), state.MISSING),
                    "Adoption does not bind the task, scope and original baseline")
            sealed.append(str(task_path))
        observed = access.non_git_inventory_capture(value, repo)
        access.non_git_inventory_projection(observed, final, state=state,
                                            read_excludes=access.repo_read_excludes(value, repo))
        unowned = access.non_git_inventory_unowned(inventory["source"], observed, scope, state=state,
                                                   read_excludes=access.repo_read_excludes(value, repo))
        if unowned:
            require(status == "blocked" and request.get("non_git_unowned_paths") == unowned,
                    "Unregistered non-Git source changes: " + ", ".join(unowned))
        else:
            require(not request.get("non_git_unowned_paths"), "Unexpected unregistered non-Git source paths")
        observation = {"schema_version": 1, "run_id": value["run_id"], "repo": repo,
                       "inventory_sha256": inventory["inventory_sha256"], "source": observed}
        observation_dir = Path(contract_path).parent / repo / "inventory-observations"
        observation_path = observation_dir / ("source-" + state.digest(observation) + ".json")
        state.guard_excluded_paths(observation_dir, access.read_policy(value), pinned=bool(access.read_policy(value)))
        state.guard_excluded_paths(observation_path, access.read_policy(value), pinned=bool(access.read_policy(value)))
        with state.open_directory(observation_dir, create=True):
            pass
        try:
            state.write_once(observation_path, observation, pinned=True)
        except FileExistsError:
            require(guarded_load(observation_path, value) == observation, "Non-Git observation differs")
        sealed.append(str(observation_path))
        non_git_observation = str(observation_path)
    elif events and events[0][2].get("git_worktree_inventory_path"):
        initial_event = events[0][2]
        inventory_path = initial_event["git_worktree_inventory_path"]
        require(initial_event.get("artifact_hashes", {}).get(inventory_path) == guarded_sha(inventory_path, value)
                and initial_event.get("git_worktree_inventory_sha256") == guarded_sha(inventory_path, value),
                "Initial Git inventory binding changed")
        inventory = access.git_worktree_inventory_validate(inventory_path, value, repo, verify_contents=False)
        inventory_names = source_names(value, repo)
        original_files = inventory_names.files(inventory["source"]["files"])
        for adoption_path in sorted(adoption_seals):
            adoption = guarded_load(adoption_path, value)
            require(isinstance(adoption, dict) and set(adoption) == {"schema_version", "repo", "path", "task_path",
                    "task_sha256", "inventory_path", "inventory_sha256", "baseline"}
                    and adoption.get("schema_version") == 1 and adoption.get("repo") == repo
                    and isinstance(adoption.get("path"), str) and isinstance(adoption.get("task_path"), str)
                    and adoption.get("inventory_path") == inventory_path
                    and adoption.get("inventory_sha256") == inventory["inventory_sha256"], "Invalid Git adoption evidence")
            adopted_path = state.relative_path(adoption["path"])
            task_path = Path(adoption["task_path"])
            baseline = adoption.get("baseline")
            require(task_path.is_absolute() and task_path.is_relative_to(Path(contract_path).parent)
                    and guarded_sha(task_path, value) == adoption.get("task_sha256")
                    and inventory_names.key(adopted_path) in inventory_names.keys(scope)
                    and isinstance(baseline, dict) and isinstance(baseline.get("path"), str)
                    and inventory_names.key(baseline["path"]) == inventory_names.key(adopted_path)
                    and baseline.get("state") == original_files.get(inventory_names.key(adopted_path), state.MISSING),
                    "Git adoption does not bind the task, scope and original baseline")
            target = Path(inventory["baseline_dir"]) / adopted_path
            state.guard_excluded_paths(target, access.read_policy(value), pinned=bool(access.read_policy(value)))
            require(state.file_state(target, pinned=True) == baseline["state"], "Git adoption baseline changed")
            sealed.append(str(task_path))
        observed = access.git_worktree_inventory_capture(value, repo)
        access.git_worktree_inventory_projection(observed, final, state=state,
                                                 read_excludes=access.repo_read_excludes(value, repo))
        unowned, git_protected = access.git_worktree_inventory_classify(inventory["source"], observed, scope, final,
            state=state, read_excludes=access.repo_read_excludes(value, repo))
        if unowned:
            require(status == "blocked" and request.get("git_worktree_unowned_paths") == unowned,
                    "Unregistered Git source changes: " + ", ".join(unowned))
        else:
            require(not request.get("git_worktree_unowned_paths"), "Unexpected unregistered Git source paths")
        observation = {"schema_version": 1, "run_id": value["run_id"], "repo": repo,
                       "inventory_sha256": inventory["inventory_sha256"], "source": observed}
        observation_dir = Path(contract_path).parent / repo / "git-inventory-observations"
        observation_path = observation_dir / ("source-" + state.digest(observation) + ".json")
        state.guard_excluded_paths(observation_dir, access.read_policy(value), pinned=bool(access.read_policy(value)))
        state.guard_excluded_paths(observation_path, access.read_policy(value), pinned=bool(access.read_policy(value)))
        with state.open_directory(observation_dir, create=True):
            pass
        try:
            state.write_once(observation_path, observation, pinned=True)
        except FileExistsError:
            require(guarded_load(observation_path, value) == observation, "Git observation differs")
        sealed.append(str(observation_path))
        git_worktree_observation = str(observation_path)
    else:
        require(not adoption_seals or (recovery_path and value.get("telemetry_policy", {}).get("agent_repair_required") is True
                and value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True),
                "Git adoption requires an operation-bound slice recovery")
        for adoption_path in sorted(adoption_seals):
            sealed += access.git_adoption_proof(contract_path, value, repo, adoption_path, scope, final)
    data = {**previous, **request, "schema_version": VERSION, "run_id": value["run_id"],
            "repo": repo, "sequence": len(events) + 1, "at": datetime.now(timezone.utc).isoformat(),
            "initial_manifest": initial_path, "scope_path": scope_path, "scope": scope,
            "source_scope_path": dependency_scope_path, "source_scope": dependency_scope,
            "excludes": exclusions, "source_fingerprint": final["fingerprint"]}
    if slice_reservation:
        data["slice_repo_reservation_path"] = slice_reservation["path"]
    if non_git_observation is not None:
        data["non_git_observation_path"] = non_git_observation
        if status != "blocked" or not unowned:
            data.pop("non_git_unowned_paths", None)
    if git_worktree_observation is not None:
        data["git_worktree_observation_path"] = git_worktree_observation
        if git_protected:
            data["git_worktree_protected_paths"] = git_protected
        else:
            data.pop("git_worktree_protected_paths", None)
        if status != "blocked" or not unowned:
            data.pop("git_worktree_unowned_paths", None)
    if value.get("autonomy") is not None:
        require(state.timestamp(value["autonomy"]["approved_at"]) <= state.timestamp(data["at"]),
                "Autonomy authorization postdates lifecycle work")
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
    data.pop("slice_plan_gap_recovery_path", None)
    data.pop("slice_failed_check_recovery_path", None)
    if recovery_path:
        require(dependency_scope == previous["source_scope"],
                "Slice repair recovery requires the recorded dependency scope")
        references, recovery_seals = (access.slice_failed_check_recovery(contract_path, value, repo, events, recovery_path, source_path, final)
                                      if failed_check_recovery else slice_plan_gap_recovery(contract_path, value, repo, events, recovery_path, source_path, final)
                                      if plan_gap_recovery else slice_repair_recovery(
                                          contract_path, value, repo, events, recovery_path, source_path, final))
        if scope != previous["scope"] or scope_path != previous["scope_path"]:
            require(references.get("scope") == str(scope_path),
                    "Expanded repo scope lacks its verified slice recovery binding")
        else:
            require("scope" not in references, "Unexpected expanded recovery scope")
        require(changed <= names.keys(scope), "Changes outside touched scope; resolve ownership first")
        data["slice_failed_check_recovery_path" if failed_check_recovery else
             "slice_plan_gap_recovery_path" if plan_gap_recovery else "slice_repair_recovery_path"] = recovery_path
        data["slice_gate_path"] = references["slice_gate"]
        if not plan_gap_recovery and not failed_check_recovery:
            data["applied_path"] = references["applied"]
        sealed += recovery_seals
    if is_grant_transition:
        target, grant_summary = apply_budget_grant(
            contract_path, value, repo, request, events, previous, data, recovery_path, gate_lineage=lineage)
        require(status == target, "Grant transition status changed during validation")
        continuity = budget_continuity(value, repo, contract_path)
        standard = value.get("autonomy", {}).get("review_fix_limit", REVIEW_FIX_BUDGET)
        if continuity:
            total = standard if value.get("autonomy") is not None else continuity["effective_limit"]
            base_limit = max(0, total - continuity["used_passes"])
        else:
            base_limit = standard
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
            review_initial = inventory["source"] if (non_git_observation is not None or git_worktree_observation is not None) else initial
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
    if request.get("autonomy_scope_descriptor_path"):
        require(data["artifact_hashes"].get(request["autonomy_scope_descriptor_path"])
                == request.get("autonomy_scope_descriptor_sha256"), "Autonomous scope descriptor changed during initialization")
    if request.get("non_git_inventory_path"):
        require(data["artifact_hashes"].get(request["non_git_inventory_path"]) == request.get("non_git_inventory_sha256"),
                "Non-Git inventory changed during initialization")
    if request.get("git_worktree_inventory_path"):
        require(data["artifact_hashes"].get(request["git_worktree_inventory_path"]) == request.get("git_worktree_inventory_sha256"),
                "Git inventory changed during initialization")
    if request.get("slice_source_scope_path"):
        require(data["artifact_hashes"].get(request["slice_source_scope_path"]) == request.get("slice_source_scope_sha256"),
                "Slice source scope changed during initialization")
    if request.get("git_slice_baselines_path"):
        require(data["artifact_hashes"].get(request["git_slice_baselines_path"]) == request.get("git_slice_baselines_sha256"),
                "Git slice baselines changed during initialization")
    if request.get("autonomy_bootstrap_path"):
        bootstrap_path = request["autonomy_bootstrap_path"]
        bootstrap = guarded_load(absolute_file(bootstrap_path, value), value)
        require(state.digest(bootstrap) == request["autonomy_bootstrap_sha256"]
                and data["artifact_hashes"].get(bootstrap_path) == guarded_sha(bootstrap_path, value),
                "Autonomous bootstrap binding changed during initialization")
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
    if status == "verified":
        validate_handoff_candidate(value, repo, data, access=access)
    state.write_once(output, data, pinned=True, before_link=before_link)
    return data
