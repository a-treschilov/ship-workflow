"""Audit recorded repository transitions and recovery evidence."""

from pathlib import Path
import re
from typing import Any, Callable, NamedTuple


class TransitionAuditAccess(NamedTuple):
    absolute_file: Callable[..., Any]
    accept_review_findings: Callable[..., Any]
    audit_review_deferral: Callable[..., Any]
    guarded_load: Callable[..., Any]
    manifest: Callable[..., Any]
    prior_lifecycle_event: Callable[..., Any]
    recorded_binding_recheck: Callable[..., Any]
    require: Callable[..., Any]
    sha: Callable[..., Any]


class RecoveryAuditAccess(NamedTuple):
    applied_findings: Callable[..., Any]
    audit_agent_implementation: Callable[..., Any]
    audit_agent_repair: Callable[..., Any]
    audit_agent_gate_repair: Callable[..., Any]
    audit_agent_review: Callable[..., Any]
    audit_agent_assessment: Callable[..., Any]
    audit_agent_matrix_refresh: Callable[..., Any]
    audit_autonomy_scope: Callable[..., Any]
    audit_non_git_inventory: Callable[..., Any]
    audit_git_worktree_inventory: Callable[..., Any]
    audit_static_preflight: Callable[..., Any]
    bound: Callable[..., Any]
    check_event_seals: Callable[..., Any]
    event_manifest: Callable[..., Any]
    guarded_load: Callable[..., Any]
    require: Callable[..., Any]
    slice_repair_recovery: Callable[..., Any]
    slice_plan_gap_recovery: Callable[..., Any]
    slice_failed_check_recovery: Callable[..., Any]
    validate_repo_finding_freshness: Callable[..., Any]
    validate_repo_partial_retry: Callable[..., Any]


def audit_transition_counters(
    contract_file,
    value,
    repo,
    events,
    registration_states,
    *,
    access,
    state,
    transitions,
    terminal,
    review_limit,
):
    """Derive review and gate repair counters from recorded transitions."""
    absolute_file = access.absolute_file
    accept_review_findings = access.accept_review_findings
    audit_review_deferral = access.audit_review_deferral
    guarded_load = access.guarded_load
    manifest = access.manifest
    prior_lifecycle_event = access.prior_lifecycle_event
    recorded_binding_recheck = access.recorded_binding_recheck
    require = access.require
    sha = access.sha
    expected_review_fixes, expected_gate_fixes, expected_round = 0, 0, 0
    prior_status = None
    for index, (_, event_path, event) in enumerate(events):
        if index == 0 and value.get("autonomy") is not None:
            require(state.timestamp(value["autonomy"]["approved_at"]) <= state.timestamp(event["at"]),
                    "Autonomy authorization postdates lifecycle work")
        status = event.get("status")
        if index and status not in terminal and events[index - 1][2].get("slice_failed_check_reservation") is not None:
            require(event.get("slice_failed_check_reservation") == events[index - 1][2]["slice_failed_check_reservation"]
                    or any(prior.get("slice_failed_check_reservation") == events[index - 1][2]["slice_failed_check_reservation"]
                           and prior.get("slice_failed_check_recovery_path") for _, _, prior in events[:index]),
                    "Pending failed-check reservation cannot be removed or replaced")
        fix_registration = str(event_path) in registration_states
        require(
            not event.get("fix_requirement_amendment_applied") or fix_registration,
            "Invalid fix amendment registration",
        )
        deferral = event.get("deferral_applied") is True
        if deferral:
            audit_review_deferral(contract_file, value, repo, events, index)
        require(status in set(transitions) | terminal, "Invalid historical lifecycle status")
        grant_same_state = event.get("budget_grant_applied") is True and status == prior_status
        grant_resumes_capped = (
            event.get("budget_grant_applied") is True
            and prior_status == "capped"
            and index >= 2
            and status == prior_lifecycle_event(events[:index])[2].get("status")
        )
        gate_correction = status == prior_status == "gates-passed" and bool(
            event.get("gate_correction_reason")
        )
        binding_recheck = index and recorded_binding_recheck(value, repo, event, events[index - 1][2],
                                                             contract_path=contract_file, events=events[:index])
        slice_gate_reservation = (index and status == prior_status
                                  and (status in {"ready", "gates-passed"} or
                                       (status in {"implemented", "edited-unverified", "reviewed", "reviewed-with-findings"}
                                        and events[index - 1][2].get("slice_failed_check_reservation") is not None))
                                  and event.get("slice_gate_reservation") is not None
                                  and event.get("slice_gate_reservation") != events[index - 1][2].get("slice_gate_reservation"))
        failed_check_reservation = (index and status == prior_status
                                    and status in {"implemented", "edited-unverified", "reviewed", "reviewed-with-findings"}
                                    and event.get("slice_failed_check_reservation") is not None
                                    and event.get("slice_failed_check_reservation") != events[index - 1][2].get("slice_failed_check_reservation"))
        if event.get("slice_failed_check_reservation") is not None and (not index or
                event.get("slice_failed_check_reservation") != events[index - 1][2].get("slice_failed_check_reservation")):
            require(failed_check_reservation, "Invalid failed-check reservation transition")
        requirement_registration = (
            status == prior_status == "ready"
            and event.get("amendment_applied") is True
            and event.get("amendment_path")
            and event.get("source_fingerprint") == events[index - 1][2].get("source_fingerprint")
        )
        if requirement_registration:
            amendment_path = absolute_file(event["amendment_path"], value)
            amendment = guarded_load(amendment_path, value)
            previous_path = events[index - 1][1]
            require(
                value["workflow"] == "ship"
                and amendment.get("approved_by") == "user"
                and amendment.get("previous_state_path") == str(previous_path)
                and amendment.get("previous_state_sha256") == sha(previous_path)
                and event.get("artifact_hashes", {}).get(str(amendment_path)) == sha(amendment_path),
                "Invalid historical requirement amendment registration",
            )
        if prior_status is not None:
            require(
                status in transitions.get(prior_status, set())
                or (prior_status in {"implemented", "edited-unverified"} and status == "edited-unverified"
                    and event.get("action") == "gate-fix" and event.get("slice_failed_check_recovery_path"))
                or (prior_status in {"implemented", "edited-unverified"} and status == "edited-unverified"
                    and event.get("action") == "gate-fix" and event.get("gate_repair_task_path") is not None
                    and not value.get("slice_schedules", {}).get(repo) and not value.get("from_review")
                    and value.get("telemetry_policy", {}).get("agent_gate_repair_required") is True)
                or status in terminal
                or (
                    prior_status == "capped"
                    and status == "reviewed-with-findings"
                    and event.get("review_acceptance_path")
                )
                or deferral
                or grant_same_state
                or grant_resumes_capped
                or gate_correction
                or requirement_registration
                or binding_recheck
                or slice_gate_reservation
                or failed_check_reservation
                or fix_registration,
                "Invalid historical lifecycle transition",
            )
        if (
            status == "reviewed-with-findings"
            and not event.get("budget_grant_applied")
            and not deferral
            and not fix_registration
            and not failed_check_reservation
            and not slice_gate_reservation
        ):
            path = accept_review_findings(
                contract_file,
                value,
                repo,
                events[:index],
                event,
                manifest(value, repo, event["source_manifest"]),
            )
            require(
                event.get("artifact_hashes", {}).get(path) == sha(path),
                "Historical review acceptance is not sealed",
            )
        if (status == "edited-unverified" and not binding_recheck and not fix_registration
                and not failed_check_reservation and not slice_gate_reservation and not event.get("slice_failed_check_recovery_path")):
            action = event.get("action")
            require(action in {"review-fix", "plan-gap", "gate-fix"}, "Invalid historical repair action")
            if action in {"review-fix", "plan-gap"}:
                expected_review_fixes += 1
            else:
                expected_gate_fixes += 1
        if slice_gate_reservation or failed_check_reservation:
            expected_gate_fixes += 1
        if (
            status in {"needs-fix", "reviewed"}
            and not event.get("budget_grant_applied")
            and not deferral
            and not fix_registration
            and not failed_check_reservation
            and not slice_gate_reservation
        ):
            expected_round += 1
        require(
            event.get("review_fix_count", 0) == expected_review_fixes,
            "Historical review-fix counter is not derived from repair events",
        )
        require(
            event.get("gate_fix_count", 0) == expected_gate_fixes,
            "Historical gate-fix counter is not derived from repair events",
        )
        require(
            event.get("latest_review_round", 0) == expected_round,
            "Historical review round is not derived from review events",
        )
        require(
            event.get("review_fix_count", 0) <= event.get("review_fix_limit", review_limit),
            "Historical review-fix counter exceeds its recorded limit",
        )
        prior_status = status
    return expected_gate_fixes


def audit_recovery_seals(contract_file, value, repo, events, *, access, registration_states=()):
    """Verify historical recovery artifacts and return the audited seals."""
    applied_findings = access.applied_findings
    bound = access.bound
    check_event_seals = access.check_event_seals
    event_manifest = access.event_manifest
    require = access.require
    slice_repair_recovery = access.slice_repair_recovery
    slice_plan_gap_recovery = access.slice_plan_gap_recovery
    validate_repo_finding_freshness = access.validate_repo_finding_freshness
    validate_repo_partial_retry = access.validate_repo_partial_retry
    inherited = {}
    verified_seals = {}
    inventory_cache = {}
    for index, (_, event_path, event) in enumerate(events):
        bound(value, repo, event)
        check_event_seals(value, repo, event, inherited, verified=verified_seals)
        access.audit_static_preflight(contract_file, value, repo, event)
        # A validated amendment registration copies the preceding lifecycle
        # state; it is not a second execution of that state's agent operation.
        failed_check_reservation = (index and event.get("status") == events[index - 1][2].get("status")
                                    and event.get("status") in {"implemented", "edited-unverified", "reviewed", "reviewed-with-findings"}
                                    and event.get("slice_failed_check_reservation") is not None
                                    and event.get("slice_failed_check_reservation") != events[index - 1][2].get("slice_failed_check_reservation"))
        slice_gate_reservation = (index and event.get("status") == events[index - 1][2].get("status")
                                  and event.get("status") in {"implemented", "edited-unverified", "reviewed", "reviewed-with-findings"}
                                  and events[index - 1][2].get("slice_failed_check_reservation") is not None
                                  and event.get("slice_gate_reservation") is not None
                                  and event.get("slice_gate_reservation") != events[index - 1][2].get("slice_gate_reservation"))
        # Budget audit verifies this same-state event and its sealed authorization;
        # its inherited reviewer or repair is not a second operation.
        if str(event_path) in registration_states or failed_check_reservation or slice_gate_reservation:
            inherited = event.get("artifact_hashes", {})
            continue
        access.audit_agent_implementation(contract_file, value, repo, events, index)
        access.audit_agent_repair(contract_file, value, repo, events, index)
        access.audit_agent_gate_repair(contract_file, value, repo, events, index)
        access.audit_agent_review(contract_file, value, repo, None, events, index)
        access.audit_agent_assessment(contract_file, value, repo, events, index)
        access.audit_agent_matrix_refresh(contract_file, value, repo, events, index)
        access.audit_autonomy_scope(contract_file, value, repo, events, index)
        access.audit_non_git_inventory(contract_file, value, repo, events, index, inventory_cache)
        access.audit_git_worktree_inventory(contract_file, value, repo, events, index, inventory_cache)
        inherited = event.get("artifact_hashes", {})
        repo_recovery = event.get("repo_repair_recovery_path")
        if repo_recovery:
            require(
                index >= 2
                and event.get("status") == "edited-unverified"
                and event.get("action") == "review-fix",
                "Invalid historical repo partial repair",
            )
            previous = events[index - 1][2]
            for key in (
                "scope",
                "scope_path",
                "source_scope",
                "source_scope_path",
                "excludes",
                "baseline_dir",
                "initial_manifest",
                "review_path",
                "review_fingerprint",
                "latest_review_round",
                "original_agent_id",
            ):
                require(event.get(key) == previous.get(key), f"Historical repo partial repair changed {key}")
            final = event_manifest(value, repo, event)
            paths, author, record = validate_repo_partial_retry(
                contract_file,
                value,
                repo,
                events[:index],
                repo_recovery,
                event.get("repair_phase_id"),
                final,
                event.get("applied_path"),
                historical=True,
                settled_at=event["at"],
            )
            require(
                event.get("current_author_agent_id") == author and set(paths) <= inherited.keys(),
                "Historical repo partial repair is not sealed",
            )
            applied, proofs = applied_findings(
                value,
                repo,
                event.get("applied_path"),
                events[index - 1][2]["review_path"],
                final,
                historical_seals=inherited,
            )
            require(
                set(record["finding_ids"]) <= {item["id"] for item in applied["applied"]}
                and set(proofs) <= inherited.keys(),
                "Historical repo partial findings lack proof",
            )
            observations = validate_repo_finding_freshness(
                value,
                applied,
                contract_file.parent / "telemetry" / f"{event['repair_phase_id']}-start.json",
                event["at"],
                historical=True,
            )
            require(set(observations) <= inherited.keys(), "Historical recovery observation is not sealed")
        recovery_path = event.get("slice_repair_recovery_path")
        if recovery_path:
            require(
                index and event["status"] == "edited-unverified" and event["action"] == "review-fix",
                "Invalid historical slice repair recovery transition",
            )
            previous = events[index - 1][2]
            for key in (
                "initial_manifest",
                "baseline_dir",
                "source_scope_path",
                "source_scope",
                "excludes",
                "original_agent_id",
                "current_author_agent_id",
                "slice_authors",
                "review_path",
                "review_fingerprint",
                "scope_amendment_path",
            ):
                require(event.get(key) == previous.get(key), f"Historical recovery changed {key}")
            references, seals = slice_repair_recovery(
                contract_file,
                value,
                repo,
                events[:index],
                recovery_path,
                event["source_manifest"],
                event_manifest(value, repo, event),
                historical_seals=inherited,
                verified=verified_seals,
            )
            if "scope" in references:
                require(event.get("scope_path") == references["scope"]
                        and event.get("scope") == access.guarded_load(references["scope"], value),
                        "Historical expanded recovery scope differs")
            else:
                require(event.get("scope_path") == previous.get("scope_path")
                        and event.get("scope") == previous.get("scope"), "Historical recovery changed scope")
            require(
                event.get("slice_gate_path") == references["slice_gate"]
                and event.get("applied_path") == references["applied"]
                and set(seals) <= inherited.keys(),
                "Historical slice repair recovery proof is not sealed",
            )
        gap_path = event.get("slice_plan_gap_recovery_path")
        if gap_path:
            require(index and event.get("status") == "edited-unverified" and event.get("action") == "plan-gap",
                    "Invalid historical slice plan-gap recovery transition")
            previous = events[index - 1][2]
            for key in ("initial_manifest", "baseline_dir", "source_scope_path", "source_scope", "excludes",
                        "original_agent_id", "current_author_agent_id", "slice_authors", "review_path",
                        "review_fingerprint", "scope_amendment_path"):
                require(event.get(key) == previous.get(key), f"Historical plan-gap recovery changed {key}")
            references, seals = slice_plan_gap_recovery(contract_file, value, repo, events[:index], gap_path,
                event["source_manifest"], event_manifest(value, repo, event), historical_seals=inherited, verified=verified_seals)
            if "scope" in references:
                require(event.get("scope_path") == references["scope"]
                        and event.get("scope") == access.guarded_load(references["scope"], value),
                        "Historical expanded plan-gap scope differs")
            else:
                require(event.get("scope_path") == previous.get("scope_path") and event.get("scope") == previous.get("scope"),
                        "Historical plan-gap recovery changed scope")
            require(event.get("slice_gate_path") == references["slice_gate"] and set(seals) <= inherited.keys(),
                    "Historical slice plan-gap recovery proof is not sealed")
        failed_path = event.get("slice_failed_check_recovery_path")
        if failed_path:
            require(index and event.get("status") == "edited-unverified" and event.get("action") == "gate-fix",
                    "Invalid historical failed-check recovery transition")
            previous = events[index - 1][2]
            for key in ("initial_manifest", "baseline_dir", "source_scope_path", "source_scope", "excludes",
                        "original_agent_id", "current_author_agent_id", "slice_authors", "review_path",
                        "review_fingerprint", "scope_amendment_path"):
                require(event.get(key) == previous.get(key), f"Historical failed-check recovery changed {key}")
            references, seals = access.slice_failed_check_recovery(contract_file, value, repo, events[:index], failed_path,
                event["source_manifest"], event_manifest(value, repo, event), historical_seals=inherited, verified=verified_seals)
            if "scope" in references:
                require(event.get("scope_path") == references["scope"]
                        and event.get("scope") == access.guarded_load(references["scope"], value),
                        "Historical expanded failed-check scope differs")
            else:
                require(event.get("scope_path") == previous.get("scope_path") and event.get("scope") == previous.get("scope"),
                        "Historical failed-check recovery changed scope")
            require(event.get("slice_gate_path") == references["slice_gate"] and set(seals) <= inherited.keys(),
                    "Historical failed-check recovery proof is not sealed")
    return verified_seals


def gate_budget_certificate(contract_path, value, repo, events, *, lineage_cache, guard_path, guarded_load,
                            guarded_sha, all_setup_replacements, require, version):
    certificate_path = guard_path(contract_path.parent / "completion.json", value)
    if not certificate_path.is_file():
        return None
    record = guarded_load(certificate_path, value)
    require(isinstance(record, dict), "Invalid completion certificate")
    require(record.get("schema_version") == version and record.get("run_id") == value["run_id"]
            and record.get("workflow") == value["workflow"] and record.get("status") == "completed",
            "Invalid completion certificate identity")
    replacements = all_setup_replacements(value, contract_path, lineage_cache=lineage_cache)
    if replacements or "setup_replacements" in record:
        require(record.get("setup_replacements") == replacements, "Completion replacement chain mismatch")
        for replacement in replacements:
            require(record.get("artifact_hashes", {}).get(replacement["closure_path"]) == replacement["closure_sha256"]
                    and record.get("artifact_hashes", {}).get(replacement["contract_path"]) == replacement["contract_sha256"],
                    "Completion replacement seal mismatch")
            require(all(record.get("artifact_hashes", {}).get(path) == digest
                        for path, digest in replacement["files"].items()), "Completion setup artifact seal mismatch")
    repos = record.get("repos")
    require(isinstance(repos, dict) and set(value["repos"]) <= repos.keys(),
            "Completion certificate is missing a contract repository")
    candidate = repos[repo]
    require(isinstance(candidate, dict), "Invalid completion certificate repository")
    certified_state = candidate.get("state_path")
    require(isinstance(certified_state, str), "Completion certificate is missing its verified state")
    anchor = next(((path, event) for _, path, event in events if str(path) == certified_state), None)
    seals = record.get("artifact_hashes")
    require(isinstance(seals, dict) and anchor is not None and anchor[1]["status"] == "verified"
            and seals.get(certified_state) == guarded_sha(anchor[0], value)
            and seals.get(str(contract_path)) == guarded_sha(contract_path, value),
            "Completion certificate state/contract seal mismatch")
    state_dir = anchor[0].parent
    sealed_states = []
    for path in map(Path, seals):
        match = re.fullmatch(r"state-(\d+)\.json", path.name)
        if match and path.parent == state_dir:
            sealed_states.append((int(match[1]), str(path)))
    require(max(sealed_states)[1] == certified_state,
            "Completion certificate does not name its latest sealed repository state")
    has_budget = ("gate_fix_budget" in candidate or "gate_fix_history_sha256" in candidate
                  or "gate_fix_budget" in anchor[1])
    return candidate if has_budget else None
