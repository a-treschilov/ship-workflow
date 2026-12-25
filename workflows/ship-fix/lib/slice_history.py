"""Audit immutable slice histories and their predecessor budgets."""

import hashlib
import json
from typing import Any, Callable, NamedTuple


class SliceHistoryAccess(NamedTuple):
    absolute_file: Callable[..., Any]
    audit_agent_review: Callable[..., Any]
    audit_slice_implementation: Callable[..., Any]
    audit_slice_repair: Callable[..., Any]
    audit_static_preflight: Callable[..., Any]
    audit_review_deferral: Callable[..., Any]
    bound: Callable[..., Any]
    budget_continuity: Callable[..., Any]
    check_event_seals: Callable[..., Any]
    check_seals: Callable[..., Any]
    guard_path: Callable[..., Any]
    guarded_history: Callable[..., Any]
    guarded_load: Callable[..., Any]
    guarded_resolve: Callable[..., Any]
    guarded_sha: Callable[..., Any]
    read_policy: Callable[..., Any]
    recorded_binding_recheck: Callable[..., Any]
    replacement_chain: Callable[..., Any]
    require: Callable[..., Any]
    reserve_predecessors: Callable[..., Any]
    timestamp: Callable[..., Any]
    validate_autonomy: Callable[..., Any]
    with_read_policy: Callable[..., Any]


def audit_slice_history(
    contract_path,
    repo,
    slice_id,
    *,
    inherited_policy=(),
    visited_contracts=(),
    strict=False,
    cache=None,
    upto_state=None,
    expected_sha256=None,
    access,
    state,
    slicer,
    version,
    transitions,
    review_limit,
):
    """Audit a slice and bind every state and continuity source to one history hash."""
    absolute_file = access.absolute_file
    audit_review_deferral = access.audit_review_deferral
    bound = access.bound
    budget_continuity = access.budget_continuity
    check_event_seals = access.check_event_seals
    check_seals = access.check_seals
    guard_path = access.guard_path
    guarded_history = access.guarded_history
    guarded_load = access.guarded_load
    guarded_resolve = access.guarded_resolve
    guarded_sha = access.guarded_sha
    read_policy = access.read_policy
    recorded_binding_recheck = access.recorded_binding_recheck
    replacement_chain = access.replacement_chain
    require = access.require
    reserve_predecessors = access.reserve_predecessors
    timestamp = access.timestamp
    with_read_policy = access.with_read_policy
    source = absolute_file(contract_path, {"_read_policy": inherited_policy})
    resolved = guarded_resolve(source, {"_read_policy": inherited_policy})
    visited = set(visited_contracts)
    require(resolved not in visited, "Historical slice reference cycle/current run")
    visited.add(resolved)
    cache = {} if cache is None else cache
    if expected_sha256 is not None:
        path = state.guard_excluded_paths(source, inherited_policy, pinned=bool(inherited_policy))
        if not inherited_policy:
            path = path.resolve()
        with state.capture_open(path) as handle:
            content = handle.read()
        require(hashlib.sha256(content).hexdigest() == expected_sha256, "Historical slice contract changed before audit")
        raw = json.loads(content)
    else:
        raw = None
    cache_key = (resolved, repo, slice_id, tuple(inherited_policy), strict, upto_state, expected_sha256)
    if cache_key in cache:
        return cache[cache_key]
    old = with_read_policy(raw if expected_sha256 is not None else guarded_load(source, {"_read_policy": inherited_policy}), inherited_policy)
    if expected_sha256 is not None:
        old["_expected_contract_sha256"] = expected_sha256
    legacy_review_limit = review_limit
    access.validate_autonomy(old)
    if old.get("autonomy") is not None:
        review_limit = old["autonomy"]["slice_review_fix_limit"]
    guard_path(source, old)
    source_sha256 = guarded_sha(source, old)
    require(expected_sha256 is None or source_sha256 == expected_sha256,
            "Historical slice contract changed during audit")
    require(
        old.get("schema_version") == version
        and old.get("workflow") in {"ship", "fix"}
        and source.parent.name == old.get("run_id")
        and repo in old.get("repos", []),
        "Invalid historical slice contract",
    )
    require("slicer_draft" not in old, "Slicer draft is not a lifecycle contract")
    if old["workflow"] == "ship":
        slicer.validate_binding(state, source, old, read_policy(old), historical=True)
    if old.get("setup_replacement") is not None:
        replacement_chain(old, source)
        pending = reserve_predecessors(old, source, guarded_sha(source, old), old)
        require(not pending, "Predecessor reservation is missing")
    state.relative_path(repo)
    state.relative_path(slice_id)
    events = guarded_history(source.parent / repo / "slices" / slice_id, old)
    if upto_state is not None:
        require(isinstance(upto_state, str), "Invalid slice history boundary")
        matches = [index for index, (_, path, _) in enumerate(events) if str(path) == upto_state]
        require(len(matches) == 1, "Slice history boundary is missing")
        events = events[:matches[0] + 1]
    require(events, "Continuity source history missing")
    inherited, prior_count, prior_status = {}, 0, None
    verified_seals = {}
    for index, (_, _, event) in enumerate(events):
        if index == 0 and old.get("autonomy") is not None:
            require(state.timestamp(old["autonomy"]["approved_at"]) <= state.timestamp(event["at"]),
                    "Autonomy authorization postdates lifecycle work")
        bound(old, repo, event)
        require(
            event.get("artifact_hashes", {}).get(str(source)) == source_sha256,
            "Continuity history does not seal its contract",
        )
        require(event.get("slice_id") == slice_id, "Continuity slice mismatch")
        status = event.get("status")
        deferral = event.get("deferral_applied") is True
        if deferral:
            audit_review_deferral(source, old, repo, events, index, slice_id)
        require(
            (prior_status is None and status == "implemented")
            or (
                prior_status is not None
                and (
                    status in transitions.get(prior_status, set())
                    or deferral
                    or status in {"blocked", "capped"}
                    or recorded_binding_recheck(old, repo, event, events[index - 1][2], slice=True)
                    or (prior_status in {"implemented", "edited-unverified"} and status == "edited-unverified"
                        and event.get("action") == "gate-fix")
                    or (prior_status == "accepted" and status == "edited-unverified"
                        and event.get("action") == "gate-fix" and event.get("integration_path"))
                    or (prior_status == "accepted" and status == "pre-review-passed"
                        and event.get("action") == "dependency-recheck" and event.get("integration_path"))
                    or (
                        prior_status == "capped"
                        and status == "needs-fix"
                        and event.get("is_continuation") is True
                    )
                )
            ),
            "Invalid continuity slice transition",
        )
        prior_status = status
        if status == "edited-unverified" and event.get("action") == "review-fix":
            prior_count += 1
        require(
            event.get("review_fix_count", 0) == prior_count,
            "Continuity slice counter is inconsistent with events",
        )
        check_event_seals(old, repo, event, inherited, verified=verified_seals)
        access.audit_static_preflight(source, old, repo, event, slice_id)
        access.audit_slice_implementation(source, old, repo, slice_id, events, index, cache=cache)
        access.audit_slice_repair(source, old, repo, slice_id, events, index, cache=cache)
        access.audit_agent_review(source, old, repo, slice_id, events, index)
        inherited = event.get("artifact_hashes", {})
    prior = budget_continuity(
        old, repo, source, slice_id, visited_contracts=visited - {resolved}, slice_cache=cache
    )
    if strict:
        if prior:
            total_limit = review_limit if old.get("autonomy") is not None else prior["effective_limit"]
            limit = max(0, total_limit - prior["used_passes"])
        else:
            limit = review_limit
        used_authorizations = set()
        for index, (_, path, event) in enumerate(events):
            if event.get("is_continuation"):
                require(
                    index > 0
                    and events[index - 1][2].get("status") == "capped"
                    and event.get("status") == "needs-fix",
                    "Invalid slice budget continuation",
                )
                authorization = absolute_file(event.get("continuation_path"), old)
                require(
                    authorization.resolve().is_relative_to(source.parent.resolve())
                    and authorization not in used_authorizations
                    and event.get("artifact_hashes", {}).get(str(authorization))
                    == guarded_sha(authorization, old),
                    "Invalid slice continuation authorization seal",
                )
                used_authorizations.add(authorization)
                record = guarded_load(authorization, old)
                bound(old, repo, record)
                previous_path, previous = events[index - 1][1:]
                require(
                    record.get("slice_id") == slice_id
                    and record.get("previous_state_path") == str(previous_path)
                    and record.get("previous_state_sha256") == guarded_sha(previous_path, old)
                    and record.get("author_agent_id") == previous.get("author_agent_id"),
                    "Invalid slice continuation authorization binding",
                )
                state.text(record.get("user_authorization"), "slice continuation authorization")
                require(
                    timestamp(previous["at"])
                    <= timestamp(record.get("approved_at"))
                    <= timestamp(event["at"]),
                    "Invalid historical slice continuation approval time",
                )
                review = guarded_load(absolute_file(previous.get("review_path"), old), old)
                require(
                    set(record.get("finding_ids", [])) == {finding["id"] for finding in review["findings"]},
                    "Slice continuation finding scope differs",
                )
                extra = record.get("additional_passes")
                require(type(extra) is int and extra > 0, "Invalid slice continuation allowance")
                limit = max(limit, previous.get("review_fix_count", 0)) + extra
            require(
                event.get("review_fix_limit", limit) == limit and event.get("review_fix_count", 0) <= limit,
                "Slice review budget differs from history",
            )
            if index:
                previous_path = str(events[index - 1][1])
                require(
                    event.get("artifact_hashes", {}).get(previous_path) == guarded_sha(previous_path, old),
                    "Slice history does not seal its predecessor",
                )
    sources = []
    if prior:
        previous = audit_slice_history(
            prior["source_contract_path"],
            repo,
            prior["source_slice_id"],
            inherited_policy=read_policy(old),
            visited_contracts=visited,
            strict=strict,
            cache=cache,
            access=access,
            state=state,
            slicer=slicer,
            version=version,
            transitions=transitions,
            review_limit=legacy_review_limit,
        )
        sources.append([str(guarded_resolve(prior["source_contract_path"], old)), previous["history_sha256"]])
    latest = events[-1][2]
    result = {
        "run_id": old["run_id"],
        "repo": repo,
        "slice_id": slice_id,
        "state_path": str(events[-1][1]),
        "state_sha256": guarded_sha(events[-1][1], old),
        "review_fix_count": prior_count,
        "historical_used_passes": prior["used_passes"] if prior else 0,
        "review_fix_limit": latest.get("review_fix_limit", review_limit),
        "history_sha256": state.digest(
            {
                "contract_sha256": source_sha256,
                "states": [(path.name, guarded_sha(path, old)) for _, path, _ in events],
                "sources": sources,
            }
        ),
        "states": len(events),
        "status": "valid",
    }
    require(guarded_sha(source, old) == source_sha256, "Historical slice contract changed during audit")
    check_seals(verified_seals, old)
    cache[cache_key] = result
    return result
