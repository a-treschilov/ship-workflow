"""Coordinate slice integration, gates and recovery."""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple


class SliceCoordinationAccess(NamedTuple):
    SLICE_TRANSITIONS: Any
    VERSION: Any
    absolute_file: Any
    applied_findings: Any
    audit_review_deferral: Any
    audit_slice_history: Any
    bound: Any
    carried_repo_scope: Any
    check_accepted_delivery: Any
    check_event_seals: Any
    check_seals: Any
    checked_slice_schedule: Any
    contract: Any
    event_manifest: Any
    fresh: Any
    gate_slice_histories: Any
    guard_path: Any
    guarded_load: Any
    guarded_resolve: Any
    guarded_sha: Any
    has_bound_pre_review: Any
    history: Any
    in_scope: Any
    integration_checkpoint: Any
    integration_resume: Any
    manifest: Any
    prepare_slice_gate: Any
    read_policy: Any
    recorded_binding_recheck: Any
    recovery_reference: Any
    require: Any
    require_unreserved: Any
    requirement_amendment_suffix: Any
    review_source_matches: Any
    scope_amendment: Any
    seal_files: Any
    slice_only_review_base: Any
    slicer: Any
    source_names: Any
    state: Any
    timestamp: Any
    with_read_policy: Any
    verify_autonomous_integration_authorization: Any
    verify_autonomous_reconciliation: Any
    verify_autonomous_plan_gap_authorization: Any
    verify_slice_plan_gap_checkpoint: Any
    verify_slice_plan_gap_edits: Any
    verify_failed_check_authorization: Any
    verify_failed_check_checkpoint: Any
    verify_failed_check_edits: Any


def integration_resume(value, repo, run, authorization, start, events, slice_id, *, access):
    """A human-bound partial-slice repair may resume a paused operation without rewriting it."""
    absolute_file = access.absolute_file
    bound = access.bound
    guard_path = access.guard_path
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    history = access.history
    manifest = access.manifest
    require = access.require
    sha = lambda path: guarded_sha(path, value)
    source_names = access.source_names
    state = access.state
    timestamp = access.timestamp
    path = authorization.get("resume_authorization_path")
    if not path:
        return None, []
    path = absolute_file(path, value)
    require(guarded_resolve(path, value).is_relative_to(run), "Integration resume authorization must be run-local")
    require(authorization.get("resume_authorization_sha256") == sha(path), "Integration resume authorization changed")
    resume = guarded_load(path, value)
    bound(value, repo, resume)
    require(resume.get("slice_id") == slice_id, "Wrong integration resume slice")
    state.text(resume.get("user_authorization"), "human integration resume authorization")
    paused_path = absolute_file(resume.get("paused_state_path"), value)
    require(resume.get("paused_state_sha256") == sha(paused_path), "Wrong paused integration state")
    found = [event for _, p, event in events if str(p) == str(paused_path)]
    require(len(found) == 1 and found[0]["status"] == "edited-unverified"
            and found[0].get("action") == "integration-fix", "Resume needs a paused integration repair")
    paused = found[0]
    require(resume.get("author_agent_id") == paused["author_agent_id"], "Wrong integration resume author")
    prior_path = absolute_file(resume.get("superseded_checkpoint_path"), value)
    require(paused.get("integration_path") == str(prior_path)
            and resume.get("superseded_checkpoint_sha256") == sha(prior_path), "Wrong superseded checkpoint")
    prior = guarded_load(prior_path, value)
    prior_auth_path = absolute_file(prior.get("authorization_path"), value)
    require(prior.get("authorization_sha256") == sha(prior_auth_path), "Superseded authorization changed")
    prior_auth = guarded_load(prior_auth_path, value)
    require(all(authorization.get(key) == prior_auth.get(key) for key in
                ("starting_slices", "edit_paths", "recertify_slices", "partial_slices",
                 "contract_sha256", "schedule_sha256")), "Resume cannot change alignment permissions")
    require(resume.get("before_manifest") == paused["source_manifest"]
            and resume.get("before_manifest_sha256") == sha(guard_path(paused["source_manifest"], value)),
            "Resume must bind the paused source manifest")
    before = manifest(value, repo, paused["source_manifest"])
    permitted = resume.get("partial_repair_paths")
    require(isinstance(permitted, dict) and permitted, "Resume needs explicit partial repair paths")
    paths = set()
    for owner, names in permitted.items():
        require(owner != slice_id and not history(run / repo / "slices" / state.relative_path(owner), value),
                "Resume repair must belong to an unsubmitted partial slice")
        require(isinstance(names, list) and names and set(names) <= set(prior_auth.get("partial_slices", {}).get(owner, [])),
                "Resume repair exceeds the checkpointed partial paths")
        paths.update(names)
    names = source_names(value, repo)
    changed = names.changed(before, start, missing=state.MISSING)
    require(changed <= names.keys(paths), "Resume changed source outside the authorized partial repair")
    require(before["head"] == start["head"], "Integration resume HEAD changed")
    require(timestamp(paused["at"]) <= timestamp(resume.get("approved_at")) <=
            timestamp(authorization.get("approved_at")), "Invalid integration resume approval time")
    require(manifest(value, repo, authorization["start_manifest_path"])["fingerprint"] == start["fingerprint"],
            "Resume checkpoint must match the authorized repaired snapshot")
    return (str(paused_path), paused), [str(path), str(paused_path), str(prior_path),
                                      str(prior_auth_path), paused["source_manifest"]]


def integration_checkpoint(value, repo, contract_path, plan, items, slice_id, previous, events, request, final, sibling_histories=None, *, verified=None, access):
    """Bind a sequential reopen to certified sibling versions, never a replacement base."""
    absolute_file = access.absolute_file
    bound = access.bound
    check_event_seals = access.check_event_seals
    guard_path = access.guard_path
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    history = access.history
    in_scope = access.in_scope
    integration_resume = access.integration_resume
    manifest = access.manifest
    require = access.require
    sha = lambda path: guarded_sha(path, value)
    source_names = access.source_names
    state = access.state
    timestamp = access.timestamp
    path = request.get("integration_path") or previous.get("integration_path")
    if not path:
        return set(), [], {}
    names = source_names(value, repo)
    path = absolute_file(path, value)
    run = guarded_resolve(Path(contract_path).parent, value)
    require(guarded_resolve(path, value).is_relative_to(run), "Integration checkpoint must be run-local")
    checkpoint = guarded_load(path, value)
    bound(value, repo, checkpoint)
    require(checkpoint.get("slice_id") == slice_id, "Wrong integration slice")
    require(checkpoint.get("schedule_sha256") == plan["schedule_sha256"]
            and checkpoint.get("contract_sha256") == sha(contract_path), "Wrong integration contract/schedule")
    state.text(checkpoint.get("user_authorization"), "integration authorization")
    authorization_path = absolute_file(checkpoint.get("authorization_path"), value)
    require(guarded_resolve(authorization_path, value).is_relative_to(run), "Integration authorization must be run-local")
    authorization = guarded_load(authorization_path, value)
    bound(value, repo, authorization)
    state.text(authorization.get("user_authorization"), "human integration authorization")
    require(checkpoint.get("authorization_sha256") == sha(authorization_path), "Integration authorization changed")
    require(authorization.get("contract_sha256") == sha(contract_path)
            and authorization.get("schedule_sha256") == plan["schedule_sha256"], "Foreign integration authorization")
    anchor = absolute_file(checkpoint.get("previous_state_path"), value)
    require(checkpoint.get("previous_state_sha256") == sha(anchor), "Wrong integration state binding")
    anchors = [event for _, event_path, event in events if str(event_path) == str(anchor)]
    require(len(anchors) == 1 and anchors[0]["status"] in {"accepted", "reviewed"},
            "Integration needs an existing reviewed/accepted anchor")
    anchored = anchors[0]
    original = authorization.get("starting_slices", {}).get(slice_id, {})
    require(original.get("author_agent_id") == anchored.get("author_agent_id")
            and any(str(event_path) == original.get("state_path")
                    and sha(event_path) == original.get("state_sha256") for _, event_path, _ in events),
            "Integration anchor is not descended from the authorized slice")
    mode = checkpoint.get("mode")
    require(mode in {"repair", "dependency-recheck"}, "Invalid integration mode")
    plan_gap = authorization.get("kind") == "autonomous-slice-plan-gap-v1"
    failed_check = authorization.get("kind") == "autonomous-slice-failed-check-v2"
    plan_seals = []
    allowed = (authorization.get("write_scopes", {}).get(slice_id, []) if failed_check else
               authorization.get("edit_paths", {}).get(slice_id, []))
    if plan_gap:
        verified = access.verify_autonomous_plan_gap_authorization(contract_path, repo, authorization_path,
                                                                    checkpoint["authorization_sha256"])
        require(verified == authorization and checkpoint["user_authorization"] == authorization["user_authorization"],
                "Autonomous plan-gap authorization differs")
        verified_checkpoint = access.verify_slice_plan_gap_checkpoint(contract_path, repo, slice_id, path, sha(path))
        require(verified_checkpoint == checkpoint, "Autonomous plan-gap checkpoint differs")
        if mode == "repair":
            entering_gap = previous.get("integration_path") != str(path) or previous.get("status") == "accepted"
            if entering_gap:
                gap_previous_path, gap_previous, gap_request, gap_final = events[-1][1], events[-1][2], request, final
            else:
                matches = [index for index, (_, _, event) in enumerate(events)
                           if event.get("integration_path") == str(path) and event.get("status") == "edited-unverified"
                           and event.get("action") == "integration-fix"]
                require(len(matches) == 1 and matches[0] > 0, "Plan-gap repair event is missing")
                index = matches[0]
                gap_previous_path, gap_previous = events[index - 1][1:]
                gap_request = events[index][2]
                gap_final = manifest(value, repo, gap_request["source_manifest"])
            allowed, plan_seals = access.verify_slice_plan_gap_edits(contract_path, value, repo, slice_id,
                gap_previous_path, gap_previous, gap_request, gap_final)
    if failed_check:
        verified_auth = access.verify_failed_check_authorization(contract_path, repo, authorization_path,
                                                                  checkpoint["authorization_sha256"])
        verified_checkpoint = access.verify_failed_check_checkpoint(contract_path, repo, slice_id, path, sha(path))
        require(verified_auth == authorization and verified_checkpoint == checkpoint
                and checkpoint["user_authorization"] == authorization["user_authorization"],
                "Failed-check integration authorization differs")
        if mode == "repair":
            entering_failed = previous.get("integration_path") != str(path) or previous.get("status") == "accepted"
            if entering_failed:
                origin_path, origin_event, repair, repair_source = events[-1][1], events[-1][2], request, final
            else:
                matches = [index for index, (_, _, event) in enumerate(events)
                           if event.get("integration_path") == str(path) and event.get("status") == "edited-unverified"
                           and event.get("action") == "integration-fix"]
                require(len(matches) == 1 and matches[0] > 0, "Failed-check repair event is missing")
                index = matches[0]
                origin_path, origin_event, repair = events[index - 1][1], events[index - 1][2], events[index][2]
                repair_source = manifest(value, repo, repair["source_manifest"])
            allowed, plan_seals = access.verify_failed_check_edits(contract_path, value, repo, slice_id,
                origin_path, origin_event, repair, repair_source)
    write_scope = items[slice_id]["write_scope"]
    require(isinstance(allowed, list) and all(in_scope(name, write_scope, names) for name in allowed),
            "Invalid authorized integration paths")
    if mode == "repair":
        require(plan_gap or allowed, "Slice has no authorized integration edits")
    else:
        require(slice_id in authorization.get("recertify_slices", []), "Dependency recheck is not authorized")
    require(checkpoint.get("author_agent_id") == anchored.get("author_agent_id")
            and request.get("author_agent_id", anchored["author_agent_id"]) == anchored["author_agent_id"],
            "Wrong integration author")
    start_path = absolute_file(checkpoint.get("start_manifest"), value)
    require(guarded_resolve(start_path, value).is_relative_to(run), "Integration manifest must be run-local")
    require(checkpoint.get("start_manifest_sha256") == sha(start_path), "Integration start manifest changed")
    start = manifest(value, repo, str(start_path))
    if authorization.get("kind") == "autonomous-slice-repo-review-v1":
        verified_auth = access.verify_autonomous_integration_authorization(contract_path, repo, authorization_path,
                                                                            checkpoint["authorization_sha256"])
        require(verified_auth == authorization and checkpoint["user_authorization"] == authorization["user_authorization"],
                "Autonomous integration authorization differs")
        approved = timestamp(authorization.get("at"))
    elif plan_gap or failed_check:
        approved = timestamp(authorization.get("at"))
    else:
        approved = timestamp(authorization.get("approved_at"))
    require(timestamp(anchored["at"]) <= approved <= timestamp(checkpoint.get("at")) <= datetime.now(timezone.utc),
            "Invalid integration authorization time")
    auth_start_path = absolute_file(authorization.get("start_manifest_path"), value)
    require(guarded_resolve(auth_start_path, value).is_relative_to(run), "Integration authorization snapshot must be run-local")
    require(authorization.get("start_manifest_sha256") == sha(auth_start_path),
            "Integration authorization snapshot changed")
    auth_start = manifest(value, repo, str(auth_start_path))
    anchored_source = manifest(value, repo, anchored["source_manifest"])
    require(auth_start["head"] == anchored_source["head"] == start["head"] == final["head"],
            "Integration HEAD changed")
    start_files, final_files = names.files(start["files"]), names.files(final["files"])
    spellings = names.spellings(start["files"].keys() | final["files"].keys() | set(anchored["touched"]))

    def target_path(name):
        return any(in_scope(path, write_scope, names) for path in spellings.get(name, {name}))

    changes = names.changed(start, final)
    own_changes = {name for name in changes if target_path(name)}
    require(names.changed(start, final, missing=state.MISSING) <= own_changes,
            "Integration foreign source changed outside target scope")
    resumed, resume_seals = integration_resume(value, repo, run, authorization, start, events, slice_id)
    if resumed is not None:
        prior_checkpoint = guarded_load(absolute_file(resumed[1]["integration_path"], value), value)
        require(all(checkpoint.get(key) == prior_checkpoint.get(key) for key in
                    ("previous_state_path", "previous_state_sha256", "author_agent_id", "slice_id", "mode")),
                "Resume cannot replace the original integration anchor")
    entering = previous.get("integration_path") != str(path) or previous.get("status") == "accepted"
    dependency_gate = ((plan_gap or failed_check) and mode == "dependency-recheck" and
        ((entering and request.get("status") == "edited-unverified" and request.get("action") == "gate-fix")
         or any(event.get("integration_path") == str(path) and event.get("status") == "edited-unverified"
                and event.get("action") == "gate-fix" for _, _, event in events)))
    dependency_review = (failed_check and mode == "dependency-recheck" and not entering and
        ((previous.get("status") == "needs-fix" and request.get("status") == "edited-unverified"
          and request.get("action") == "review-fix")
         or any(event.get("integration_path") == str(path) and event.get("status") == "edited-unverified"
                and event.get("action") == "review-fix" for _, _, event in events)))
    if entering:
        require((resumed is not None and resumed[0] == str(events[-1][1])) or str(anchor) == str(events[-1][1]),
                "Integration checkpoint must bind the immediately preceding state")
        require(all(event.get("integration_path") != str(path) for _, _, event in events),
                "Integration checkpoint already consumed")
        require((resumed is not None and mode == "repair" and request.get("status") == "pre-review-passed"
                 and request.get("action") == "integration-resume") or
                (resumed is None and mode == "repair" and request.get("status") == "edited-unverified"
                 and request.get("action") == "integration-fix") or
                (resumed is None and mode == "dependency-recheck" and request.get("status") == "pre-review-passed"
                 and request.get("action") == "dependency-recheck") or
                (resumed is None and dependency_gate and request.get("status") == "edited-unverified"
                 and request.get("action") == "gate-fix"),
                "Integration starts with its authorized repair or dependency recheck")
        origin = resumed[1] if resumed is not None else anchored
        origin_files = names.files(manifest(value, repo, origin["source_manifest"])["files"])
        for name in names.keys(anchored["touched"]):
            require(start_files.get(name, state.MISSING) == origin_files.get(name, state.MISSING),
                    "Integration start differs from the anchored slice source")
            if resumed is not None:
                require(final_files.get(name, state.MISSING) == start_files.get(name, state.MISSING),
                        "Integration resume cannot add target source edits")
    require(request.get("base_manifest", previous["base_manifest"]) == previous["base_manifest"],
            "Integration cannot replace the original slice base")
    supplemental_seals = list(plan_seals)
    desired = set(request.get("touched", previous["touched"]))
    if names.keys(desired) - names.keys(anchored["touched"]):
        require((authorization.get("kind") == "autonomous-slice-repo-review-v1" or plan_gap or failed_check) and mode == "repair",
                "Only an autonomous repair may reconcile additional paths")
        if plan_gap or failed_check:
            require(names.keys(desired) - names.keys(anchored["touched"]) <= names.keys(allowed),
                    "Plan-gap touched scope includes unverified paths")
        elif entering:
            origin_path, origin_event, repair, repair_source = events[-1][1], events[-1][2], request, final
        else:
            matches = [index for index, (_, _, event) in enumerate(events)
                       if event.get("integration_path") == str(path) and event.get("status") == "edited-unverified"
                       and event.get("action") == "integration-fix"]
            require(len(matches) == 1 and matches[0] > 0, "Integration reconciliation has no original repair")
            index = matches[0]
            origin_path, origin_event, repair = events[index - 1][1], events[index - 1][2], events[index][2]
            repair_source = manifest(value, repo, repair["source_manifest"])
        if not plan_gap and not failed_check:
            extra, supplemental_seals = access.verify_autonomous_reconciliation(
                contract_path, value, repo, slice_id, path, checkpoint, origin_path, origin_event, repair, repair_source)
            require(names.keys(desired) - names.keys(anchored["touched"]) <= names.keys(extra),
                    "Integration touched scope includes unverified reconciliation")
            allowed = list(allowed) + extra
    require(names.keys(previous["touched"]) <= names.keys(desired) <= names.keys(previous["touched"]) | names.keys(allowed),
            "Integration checkpoint cannot expand the slice touched scope")
    require(own_changes <= names.keys(allowed) if mode == "repair" else
            own_changes <= names.keys(anchored["touched"]) if dependency_gate or dependency_review else not own_changes,
            "Source changed outside the authorized integration edits")
    foreign = set()
    sealed = [str(path), str(authorization_path), str(anchor), str(start_path), str(auth_start_path), *resume_seals,
              *supplemental_seals]
    bindings = checkpoint.get("slice_states")
    require(isinstance(bindings, dict) and slice_id not in bindings, "Invalid integration sibling bindings")
    require(set(bindings) == set(authorization.get("starting_slices", {})) - {slice_id},
            "Integration checkpoint omits an authorized sibling binding")
    verified_bindings = {}
    for identifier, binding in bindings.items():
        require(identifier in items, "Unknown integration sibling")
        sibling_events = (history(run / repo / "slices" / identifier, value) if sibling_histories is None
                          else sibling_histories[identifier])
        require(sibling_events, "Integration sibling has no history")
        event_path, event = sibling_events[-1][1:]
        require(guarded_resolve(guard_path(binding["path"], value), value) == guarded_resolve(event_path, value)
                and binding["sha256"] == sha(event_path),
                "Integration sibling state changed")
        require(event.get("status") == "accepted", "Integration sibling is not accepted")
        verified_bindings[identifier] = binding
        inherited = {}
        for _, _, historical in sibling_events:
            bound(value, repo, historical)
            require(historical.get("slice_id") == identifier
                    and historical.get("schedule_sha256") == plan["schedule_sha256"], "Foreign sibling history")
            check_event_seals(value, repo, historical, inherited, verified=verified)
            inherited = historical.get("artifact_hashes", {})
        for name, recorded in event["accepted_files"].items():
            require(in_scope(name, items[identifier]["write_scope"], names), "Sibling path outside its approved scope")
            key = names.key(name)
            require(start_files.get(key, state.MISSING) == recorded,
                    "Integration sibling does not match its acceptance")
            require(final_files.get(key, state.MISSING) == recorded,
                    "Integration sibling source changed")
            foreign.add(key)
        sealed.append(str(event_path))
    partial = checkpoint.get("partial_slices", {})
    require(isinstance(partial, dict), "Invalid partial integration slices")
    authorized_partial = authorization.get("partial_slices", {})
    authorized_files = names.files(auth_start["files"])
    require(partial == authorized_partial, "Integration checkpoint omits authorized partial provenance")
    for identifier, paths in partial.items():
        require(identifier in items and identifier != slice_id and identifier not in bindings,
                "Invalid partial slice owner")
        require(not history(run / repo / "slices" / identifier, value), "Partial slice already has lifecycle history")
        require(isinstance(paths, list) and paths == authorized_partial.get(identifier),
                "Partial integration paths lack explicit authorization")
        for name in paths:
            require(in_scope(name, items[identifier]["write_scope"], names), "Partial path outside its approved scope")
            key = names.key(name)
            recorded = authorized_files.get(key, state.MISSING)
            require(recorded != state.MISSING, "Partial integration path missing from authorized snapshot")
            require(start_files.get(key) == recorded and final_files.get(key) == recorded,
                    "Partial integration source changed")
            foreign.add(key)
        sealed.append(authorization["start_manifest_path"])
    base = manifest(value, repo, anchored["base_manifest"])
    if authorization.get("kind") in {"autonomous-slice-repo-review-v1", "autonomous-slice-plan-gap-v1",
                                     "autonomous-slice-failed-check-v2"}:
        reviewed = guarded_load(absolute_file(authorization["previous_state_path"], value), value)
        for key in names.keys(reviewed.get("source_scope", [])):
            if target_path(key) or key in foreign:
                continue
            recorded = authorized_files.get(key, state.MISSING)
            require(start_files.get(key, state.MISSING) == recorded == final_files.get(key, state.MISSING),
                    "Integration dependency source changed")
            foreign.add(key)
    foreign_at_start = {name for name in names.changed(base, start) if not target_path(name)}
    require(foreign_at_start <= foreign, "Integration checkpoint omits foreign source provenance")
    return foreign, sealed, verified_bindings if entering else {}


def predecessor_provenance(value, repo, contract_path, items, slice_id, final, request, *, access):
    """First implementation may include source accepted by its dependencies, pinned to each accepted state."""
    bound = access.bound
    history = access.history
    in_scope = access.in_scope
    require = access.require
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    sha = lambda path: guarded_sha(path, value)
    source_names = access.source_names
    state = access.state
    bindings = request.get("predecessor_states")
    require(isinstance(bindings, dict) and bindings, "Predecessor provenance needs predecessor_states")
    require(set(bindings) == set(items[slice_id]["depends_on"]),
            "Predecessor provenance must bind every dependency exactly")
    run = guarded_resolve(Path(contract_path).parent, value)
    names = source_names(value, repo)
    final_files = names.files(final["files"])
    covered, sealed = {}, []
    for identifier in sorted(bindings):
        binding = bindings[identifier]
        require(isinstance(binding, dict) and set(binding) == {"path", "sha256"}, "Invalid predecessor binding")
        events = history(run / repo / "slices" / identifier, value)
        require(events, "Predecessor has no lifecycle history")
        event_path, event = events[-1][1:]
        require(guarded_resolve(binding["path"], value) == guarded_resolve(event_path, value)
                and binding["sha256"] == sha(event_path),
                "Predecessor state changed")
        bound(value, repo, event)
        require(event.get("status") == "accepted", "Predecessor is not accepted")
        for name, recorded in event["accepted_files"].items():
            require(in_scope(name, items[identifier]["write_scope"], names), "Predecessor path outside its approved scope")
            key = names.key(name)
            require(key not in covered or covered[key] == recorded, "Conflicting predecessor file states")
            covered[key] = recorded
        sealed.append(str(event_path))
    # Only paths whose current bytes equal the predecessor's accepted bytes are foreign-provenanced.
    matched = {name for name, recorded in covered.items()
               if final_files.get(name, state.MISSING) == recorded}
    return matched, sealed


def slice_gate(contract_path, repo, schedule_path, initial_path, source_path, out, amendment_path=None, *, access):
    prepare_slice_gate = access.prepare_slice_gate
    state = access.state
    record = prepare_slice_gate(contract_path, repo, schedule_path, initial_path, source_path, amendment_path)
    state.write_once(out, record)


def prepare_slice_gate(contract_path, repo, schedule_path, initial_path, source_path, amendment_path=None, *, access):
    """Certify that every slice is accepted, current and not stale before the repo-level lifecycle starts."""
    VERSION = access.VERSION
    absolute_file = access.absolute_file
    carried_repo_scope = access.carried_repo_scope
    check_accepted_delivery = access.check_accepted_delivery
    check_event_seals = access.check_event_seals
    checked_slice_schedule = access.checked_slice_schedule
    contract = access.contract
    fresh = access.fresh
    guarded_load = access.guarded_load
    guarded_sha = access.guarded_sha
    has_bound_pre_review = access.has_bound_pre_review
    history = access.history
    manifest = access.manifest
    read_policy = access.read_policy
    require = access.require
    require_unreserved = access.require_unreserved
    requirement_amendment_suffix = access.requirement_amendment_suffix
    scope_amendment = access.scope_amendment
    seal_files = access.seal_files
    sha = lambda path: guarded_sha(path, value)
    slice_only_review_base = access.slice_only_review_base
    slicer = access.slicer
    source_names = access.source_names
    state = access.state
    with_read_policy = access.with_read_policy
    value = contract(contract_path)
    slicer.require_setup(state, Path(contract_path), value, read_policy(value))
    require_unreserved(value, contract_path, repo)
    schedule, plan = checked_slice_schedule(value, repo, schedule_path)
    initial = manifest(value, repo, initial_path)
    names = source_names(value, repo)
    root = Path(contract_path).parent / repo / "slices"
    latest, touched, authors, sealed = {}, set(), {}, [contract_path, schedule_path, initial_path, source_path]
    carried, carried_seals = carried_repo_scope(value, repo, schedule)
    sealed += carried_seals
    for applied in value.get("_amendments", []):
        sealed.append(applied["path"])
    slice_cache = {}
    for item in schedule["slices"]:
        events = history(root / item["id"], value)
        require(events and events[-1][2]["status"] == "accepted", f"Slice not accepted: {item['id']}")
        if value.get("telemetry_policy", {}).get("agent_slice_implementation_required"):
            access.audit_slice_history(contract_path, repo, item["id"], strict=True, cache=slice_cache)
        inherited_seals = {}
        immutable_paths = []
        for _, _, event in events:
            immutable_paths = check_event_seals(value, repo, event, inherited_seals)
            inherited_seals = event.get("artifact_hashes", {})
        contributions = {c["criterion_id"] for c in item["contributions"]}
        for applied in value.get("_amendments", []):
            if applied["criterion_id"] not in contributions:
                continue
            suffix = requirement_amendment_suffix(value, applied["criterion_id"])
            require(events[-1][2].get("amendment_sha256") in suffix,
                    "Amended slice requires current review and acceptance")
            accepted_review = guarded_load(absolute_file(events[-1][2].get("review_path"), value), value)
            require(accepted_review.get("amendment_sha256") in suffix,
                    "Amended slice requires current review and acceptance")
        latest[item["id"]] = events[-1]
        if has_bound_pre_review(value, repo):
            sealed += check_accepted_delivery(value, repo, item, events[-1][2])
        touched |= set(events[-1][2]["touched"])
        authors[item["id"]] = events[-1][2]["author_agent_id"]
        sealed += [str(events[-1][1]), *immutable_paths]
    # Repo certification binds ignored dependencies as well as writable source. Use
    # the repo lifecycle's already frozen dependency scope and exclusions, otherwise
    # this gate could never certify the same fingerprint as the next transition.
    # Slice-only historical callers without a repo lifecycle retain their old scope.
    repo_events = history(root.parent, value)
    dependency_scope, exclusions = [], []
    additions = []
    if repo_events:
        inherited_seals = {}
        for _, _, event in repo_events:
            check_event_seals(value, repo, event, inherited_seals)
            inherited_seals = event.get("artifact_hashes", {})
        repo_state = repo_events[-1][2]
        require(names.keys(carried) <= names.keys(repo_state.get("scope", [])),
                "Carried repository paths are missing from repo scope")
        dependency_scope = repo_state.get("source_scope", [])
        exclusions = repo_state.get("excludes", [])
        repo_initial = manifest(value, repo, repo_state["initial_manifest"])
        require(initial["fingerprint"] == repo_initial["fingerprint"],
                "Slice gate initial manifest differs from repo initial source")
        sealed.append(str(repo_events[-1][1]))
        if amendment_path:
            additions, amendment_seals = scope_amendment(contract_path, value, repo, amendment_path,
                                                          repo_events, initial)
            amendment = guarded_load(amendment_path, value)
            require(amendment["slice_states"] == {i: sha(p) for i, (_, p, _) in latest.items()},
                    "Scope amendment accepted slices changed")
            sealed += amendment_seals
        else:
            require(not repo_state.get("scope_amendment_path"), "Scope amendment required by repo history")
    else:
        require(not amendment_path and not carried, "Repo-owned paths require initialized repo history")
    final = fresh(value, repo, source_path, sorted(touched | set(dependency_scope) | set(additions) | set(carried)), exclusions)
    final_files = names.files(final["files"])
    if carried:
        source_contract = carried_seals[0]
        predecessor = with_read_policy(guarded_load(source_contract, value), read_policy(value))
        historical = manifest(predecessor, repo, carried_seals[-1])
        initial_files, historical_files = names.files(initial["files"]), names.files(historical["files"])
        for name in names.keys(carried):
            require(initial_files.get(name, state.MISSING) == historical_files.get(name, state.MISSING)
                    and final_files.get(name, state.MISSING) == historical_files.get(name, state.MISSING),
                    f"Carried repository path differs from predecessor: {name}")
    for identifier, (_, path, event) in latest.items():
        for name, recorded in event["accepted_files"].items():
            require(final_files.get(names.key(name), state.MISSING) == recorded,
                    f"Slice {identifier} is stale: {name} changed after acceptance; re-review it")
        for dep, dep_sha in event["dependency_states"].items():
            require(sha(latest[dep][1]) == dep_sha, f"Slice {identifier} is stale: predecessor {dep} was re-accepted")
    if (value.get("original_review_base", {}).get("repo") == repo
            and not any(item.get("repo") == repo and item.get("slice_id") is None
                        for item in value.get("budget_continuity", []))):
        require(repo_events, "Slice-only carryover requires initialized repo history")
        base_seals, owners, changed_paths = slice_only_review_base(
            value, repo, contract_path, repo_state.get("scope", []), repo_state.get("baseline_dir"), startup=initial)
        for path in changed_paths:
            require(path in names.keys(latest[owners[path]][2]["touched"]),
                    f"Slice-only predecessor path lacks fresh acceptance: {path}")
        sealed += base_seals
    unowned = names.changed(initial, final) - names.keys(touched | set(additions) | set(carried))
    require(not unowned, "Repo changes not owned by any accepted slice: " + ", ".join(sorted(unowned)))
    if amendment_path:
        before = manifest(value, repo, guarded_load(amendment_path, value)["before_manifest"])
        require(names.changed(before, final) <= names.keys(additions), "Scope amendment changed unapproved source")
    record = {"schema_version": VERSION, "run_id": value["run_id"], "repo": repo,
                           "source_fingerprint": final["fingerprint"], "slice_authors": authors,
                           "amendment_sha256": value.get("_amendment", {}).get("sha256"),
                           "slices": {i: sha(p) for i, (_, p, _) in latest.items()},
                           "touched_union": sorted(touched | set(carried)), "cross_slice_criteria": plan["cross_slice_criteria"],
                           "schedule_sha256": plan["schedule_sha256"], "artifact_hashes": seal_files(sealed, value)}
    if amendment_path:
        record["scope_amendment_path"] = str(amendment_path)
        record["amended_paths"] = sorted(additions)
    if carried:
        record["carried_repo_paths"] = sorted(carried)
    return record


def slice_repair_recovery(contract_path, value, repo, events, recovery_path, source_path, final, historical_seals=None, *, verified=None, access):
    """Account for accepted slice repairs without recreating a repo author phase."""
    SLICE_TRANSITIONS = access.SLICE_TRANSITIONS
    absolute_file = access.absolute_file
    applied_findings = access.applied_findings
    audit_review_deferral = access.audit_review_deferral
    bound = access.bound
    check_seals = access.check_seals
    event_manifest = access.event_manifest
    gate_slice_histories = access.gate_slice_histories
    guard_path = access.guard_path
    history = access.history
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    integration_checkpoint = access.integration_checkpoint
    prepare_slice_gate = access.prepare_slice_gate
    recorded_binding_recheck = access.recorded_binding_recheck
    recovery_reference = access.recovery_reference
    require = access.require
    review_source_matches = access.review_source_matches
    sha = lambda path: guarded_sha(path, value)
    source_names = access.source_names
    state = access.state
    timestamp = access.timestamp
    run_path = Path(contract_path).parent
    run = guarded_resolve(run_path, value)
    live = historical_seals is None
    own_verification = verified is None
    if own_verification:
        verified = {}
    declaration = value.get("slice_schedules", {}).get(repo)
    require(declaration and events and events[-1][2]["status"] == "needs-fix",
            "Slice repair recovery requires a sliced repo in needs-fix")
    previous_path, previous = events[-1][1:]
    recovery_path = absolute_file(recovery_path, value)
    require(guarded_resolve(recovery_path, value).is_relative_to(run), "Slice repair recovery must be run-local")
    recovery = guarded_load(recovery_path, value)
    bound(value, repo, recovery)
    references = {key: recovery_reference(run, recovery.get(key), key, value)
                  for key in ("previous_state", "review", "slice_gate", "applied")}
    expanded_scope = None
    if recovery.get("scope") is not None:
        require(value.get("telemetry_policy", {}).get("agent_repair_required") is True
                and value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True,
                "Expanded recovery scope requires autonomous slice authors")
        references["scope"] = recovery_reference(run, recovery["scope"], "scope", value)
        expanded_scope = guarded_load(references["scope"], value)
        require(isinstance(expanded_scope, list) and all(isinstance(item, str) and state.relative_path(item) == item
                                                        for item in expanded_scope)
                and expanded_scope == sorted(set(expanded_scope)), "Invalid expanded recovery scope")
    require(references["previous_state"] == str(previous_path) and references["review"] == previous["review_path"],
            "Slice repair recovery must bind the current needs-fix state and repo review")
    schedule_path = absolute_file(declaration["path"], value)
    schedule = guarded_load(schedule_path, value)
    items = {item["id"]: item for item in schedule["slices"]}
    gate = guarded_load(references["slice_gate"], value)
    bound(value, repo, gate)
    original_gate_path = absolute_file(previous.get("slice_gate_path"), value)
    original_gate = guarded_load(original_gate_path, value)
    bound(value, repo, original_gate)
    before = event_manifest(value, repo, previous)
    repo_review = guarded_load(references["review"], value)
    bound(value, repo, repo_review)
    require(repo_review.get("round") == previous.get("latest_review_round") and
            repo_review.get("source_fingerprint") == before["fingerprint"] and
            original_gate.get("source_fingerprint") == before["fingerprint"],
            "Slice repair recovery needs the original gate and review on the needs-fix source")
    for path in (original_gate_path, references["review"]):
        require(previous["artifact_hashes"].get(str(path)) == sha(path),
                "Original slice gate and repo review must be sealed by needs-fix")
    for proof_gate in (original_gate, gate):
        require(proof_gate.get("schedule_sha256") == declaration["sha256"] == sha(schedule_path),
                "Slice gate schedule changed")
        require(isinstance(proof_gate.get("artifact_hashes"), dict), "Slice gate is missing artifact seals")
        check_seals(proof_gate["artifact_hashes"], value, verified=verified)
    require(gate.get("source_fingerprint") == final["fingerprint"] and
            all(gate["artifact_hashes"].get(str(path)) == sha(path) for path in (source_path, previous_path)),
            "Slice gate is stale for needs-fix or the source capture. Run slice-gate again")
    require(guarded_resolve(source_path, value).is_relative_to(run), "Recovery source manifest must be run-local")
    names = source_names(value, repo)
    require(before["head"] == final["head"], "Slice repair recovery cannot adopt a changed HEAD")
    changed = names.changed(before, final, missing=state.MISSING)
    require(changed, "Slice repair recovery needs a source change since the repo review")
    require(changed <= names.keys(expanded_scope if expanded_scope is not None else previous["scope"]),
            "Slice repair recovery found changed frozen dependencies or source outside repo scope")
    if live:
        expected_gate = prepare_slice_gate(contract_path, repo, str(schedule_path),
                                           previous["initial_manifest"], source_path,
                                           previous.get("scope_amendment_path"))
        require(gate == expected_gate, "Slice gate differs from current acceptance proof. Run slice-gate again")
    histories = {identifier: history(run_path / repo / "slices" / state.relative_path(identifier), value)
                 for identifier in items}
    originals = gate_slice_histories(value, repo, original_gate, histories, verified=verified)
    current = gate_slice_histories(value, repo, gate, histories, verified=verified)
    if live:
        require(all(len(current[identifier]) == len(events) for identifier, events in histories.items()),
                "Slice gate is stale for current slice states. Run slice-gate again")
    if expanded_scope is not None:
        expected_scope = set(previous["scope"])
        for prefix in current.values():
            expected_scope.update(prefix[-1][2]["touched"])
        require(set(expanded_scope) == expected_scope and set(expanded_scope) != set(previous["scope"]),
                "Expanded recovery scope differs from accepted slice paths")
    plan = {"schedule_sha256": declaration["sha256"]}
    old_files, final_files = names.files(before["files"]), names.files(final["files"])
    reopened = {identifier for identifier in items if gate["slices"][identifier] != original_gate["slices"][identifier]}
    bindings = recovery.get("slices")
    require(isinstance(bindings, dict) and set(bindings) == reopened,
            "Slice repair recovery must bind every reaccepted slice")
    # A same-state repo grant may postdate the original repo review.
    review_event = next((event for _, _, event in reversed(events)
                         if event["status"] == "needs-fix" and not event.get("budget_grant_applied")), None)
    require(review_event and review_event["review_path"] == references["review"],
            "Slice repair recovery could not find the original repo review event")
    review_at = timestamp(review_event["at"])
    owned, edited_slices = set(), set()
    for identifier, prefix in current.items():
        _, old_path, old = originals[identifier][-1]
        _, accepted_path, accepted = prefix[-1]
        require(set(accepted["dependency_states"]) == set(items[identifier]["depends_on"]) and
                all(gate["slices"].get(dep) == digest for dep, digest in accepted["dependency_states"].items()),
                f"Slice {identifier} has stale dependency acceptance. Recheck and reaccept it")
        for event, files in ((old, old_files), (accepted, final_files)):
            accepted_files = event["accepted_files"]
            require(set(accepted_files) == set(event["touched"]) and
                    all(files.get(names.key(path), state.MISSING) == recorded
                        for path, recorded in accepted_files.items()),
                    f"Slice {identifier} source differs from its acceptance")
        if identifier not in reopened:
            continue
        binding = bindings[identifier]
        require(isinstance(binding, dict), f"Invalid recovery binding for slice {identifier}")
        checkpoint_path = recovery_reference(run, binding.get("checkpoint"), f"{identifier} checkpoint", value)
        require(recovery_reference(run, binding.get("previous_state"), f"{identifier} previous state", value) == str(old_path) and
                recovery_reference(run, binding.get("accepted_state"), f"{identifier} acceptance", value) == str(accepted_path),
                f"Stale slice recovery versions for {identifier}")
        suffix = prefix[len(originals[identifier]):]
        require(suffix, f"Slice {identifier} did not advance from the review gate")
        checkpoint = guarded_load(checkpoint_path, value)
        require(checkpoint.get("previous_state_path") == str(old_path),
                f"Slice {identifier} checkpoint is stale for the original acceptance")
        authorization_path = absolute_file(checkpoint.get("authorization_path"), value)
        authorization = guarded_load(authorization_path, value)
        if authorization.get("kind") == "autonomous-slice-repo-review-v1":
            verified_auth = access.verify_autonomous_integration_authorization(contract_path, repo, authorization_path,
                                                                                checkpoint["authorization_sha256"])
            require(verified_auth == authorization, "Autonomous integration authorization differs")
            approved = timestamp(authorization.get("at"))
        else:
            approved = timestamp(authorization.get("approved_at"))
        require(approved >= review_at,
                f"Slice {identifier} checkpoint authorization predates the repo review")
        target_scope = accepted["touched"] if authorization.get("kind") == "autonomous-slice-repo-review-v1" else old["touched"]
        target_delta = changed & names.keys(target_scope)
        if target_delta:
            require(not owned & target_delta, "Slice repair recovery has overlapping changed file ownership")
            if value.get("telemetry_policy", {}).get("agent_repair_required"):
                require(value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True
                        and authorization.get("kind") == "autonomous-slice-repo-review-v1",
                        "Slice repo recovery requires operation-bound integration authors")
                access.audit_slice_history(contract_path, repo, identifier, strict=True, upto_state=str(accepted_path))
            owned |= target_delta
            edited_slices.add(identifier)
        for sequence, _, event in suffix:
            prior_path, prior = prefix[sequence - 2][1:]
            require(all(event[field] == old[field] for field in ("author_agent_id", "base_manifest")),
                    f"Slice {identifier} changed author or base during integration repair")
            if authorization.get("kind") == "autonomous-slice-repo-review-v1":
                require(names.keys(prior["touched"]) <= names.keys(event["touched"]) <= names.keys(accepted["touched"]),
                        f"Slice {identifier} changed its integration scope inconsistently")
            else:
                require(event["touched"] == old["touched"], f"Slice {identifier} changed its integration scope")
            require(event.get("integration_path") == checkpoint_path and
                    all(event["artifact_hashes"].get(str(path)) == sha(guard_path(path, value))
                        for path in (prior_path, checkpoint_path, event["source_manifest"])),
                    f"Slice {identifier} repair chain does not seal the supplied checkpoint and sources")
            boundary = timestamp(event["at"])
            require(timestamp(checkpoint.get("at")) <= boundary, "Integration checkpoint postdates its slice state")
            status, prior_status = event["status"], prior["status"]
            if event.get("deferral_applied"):
                audit_review_deferral(contract_path, value, repo, prefix, sequence - 1, identifier)
            require(status in SLICE_TRANSITIONS.get(prior_status, set())
                    or event.get("deferral_applied") is True
                    or recorded_binding_recheck(value, repo, event, prior, slice=True)
                    or (prior_status == "accepted" and status == "pre-review-passed"
                        and event.get("action") == "dependency-recheck")
                    or (prior_status == "capped" and status == "needs-fix" and event.get("is_continuation"))
                    or (prior_status == "capped" and status == "reviewed-with-findings"
                        and event.get("review_acceptance_path"))
                    or status == "capped" and prior_status == "needs-fix",
                    f"Slice {identifier} has an invalid transition before acceptance")
            siblings = {other: [entry for entry in history if timestamp(entry[2]["at"]) <= boundary]
                        for other, history in current.items() if other != identifier}
            snapshot = event_manifest(value, repo, event)
            integration_checkpoint(value, repo, contract_path, plan, items, identifier, prior,
                                   prefix[:sequence - 1], event, snapshot, sibling_histories=siblings,
                                   verified=verified)
        snapshot = event_manifest(value, repo, accepted)
        reviewed = prefix[-2][2]
        accepted_review = absolute_file(accepted.get("review_path"), value)
        require(accepted.get("review_path") == reviewed.get("review_path")
                and accepted["artifact_hashes"].get(str(accepted_review)) == sha(accepted_review)
                and review_source_matches(value, repo, reviewed, prefix[:-1], snapshot),
                f"Slice {identifier} acceptance requires a sealed review of the accepted source")
        snapshot_files = names.files(snapshot["files"])
        require(all(snapshot_files.get(names.key(path), state.MISSING) == recorded
                    for path, recorded in accepted["accepted_files"].items()),
                f"Slice {identifier} acceptance differs from its sealed source")
    require(changed == owned, "Slice repair recovery cannot attribute all source changes to authorized slices: "
            + ", ".join(sorted(changed - owned)))
    result, proofs = applied_findings(value, repo, references["applied"], references["review"], final, historical_seals)
    finding_slices = recovery.get("finding_slices")
    require(isinstance(finding_slices, dict) and set(finding_slices) == {item["id"] for item in result["applied"]},
            "Slice repair recovery must bind each applied finding to its changed slices")
    covered = set()
    for identifiers in finding_slices.values():
        require(isinstance(identifiers, list) and identifiers and all(isinstance(i, str) for i in identifiers)
                and set(identifiers) <= edited_slices
                and len(set(identifiers)) == len(identifiers), "Invalid applied finding slice scope")
        covered.update(identifiers)
    require(covered == edited_slices, "Slice repair recovery has changed slices without applied finding proof")
    if own_verification:
        check_seals(verified, value)
    return references, [str(recovery_path), *references.values(), *gate["artifact_hashes"], *proofs]
