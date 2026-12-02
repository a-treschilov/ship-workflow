"""Versioned workflow validation; never executes checks or launches agents."""

from datetime import datetime, timezone
import copy
from contextlib import contextmanager, ExitStack
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import stat
import subprocess

import importlib.util

_spec = importlib.util.spec_from_file_location("workflow_state_helpers", Path(__file__).with_name("ship_state.py"))
state = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(state)
_spec = importlib.util.spec_from_file_location("workflow_store", Path(__file__).with_name("ship_store.py"))
store = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(store)
_spec = importlib.util.spec_from_file_location("workflow_slicer", Path(__file__).with_name("ship_slicer.py"))
slicer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(slicer)


def _load_internal(name):
    """Load a bundled domain module beside the installed helper directory."""
    path = Path(__file__).resolve().parent.parent / "lib" / (name + ".py")
    spec = importlib.util.spec_from_file_location("workflow_" + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


scope = _load_internal("scope")
glob_regex = scope.glob_regex
in_scope = scope.in_scope
contract_rules = _load_internal("contract_rules")
gate_lineage = _load_internal("gate_lineage")
predecessor_telemetry = _load_internal("predecessor_telemetry")
predecessor_phases = _load_internal("predecessor_phases")
slice_history = _load_internal("slice_history")
recovery_reservation = _load_internal("recovery_reservation")
recovery_dependencies = _load_internal("recovery_dependencies")
review_budget_rules = _load_internal("review_budget")
budget_continuity_rules = _load_internal("budget_continuity")
related_runs = _load_internal("related_runs")
lifecycle_rules = _load_internal("lifecycle_rules")
transition_inputs = _load_internal("transition_inputs")
repo_edits = _load_internal("repo_edits")
evidence_proofs = _load_internal("evidence_proofs")
evidence_batch = _load_internal("evidence_batch")
evidence_record = _load_internal("evidence_record")
phase_events = _load_internal("phase_events")
guarded_artifacts = _load_internal("guarded_artifacts")
history_reader = _load_internal("history_reader")
_artifact_access = guarded_artifacts.GuardedArtifacts(state)
sha = _artifact_access.sha
read_policy = _artifact_access.read_policy
declared_read_policy = _artifact_access.declared_read_policy
with_read_policy = _artifact_access.with_read_policy
guard_path = _artifact_access.guard_path
guarded_resolve = _artifact_access.guarded_resolve
run_local_evidence_path = _artifact_access.run_local_evidence_path
require_writable_run = _artifact_access.require_writable_run
guarded_entries = _artifact_access.guarded_entries
guarded_names = _artifact_access.guarded_names
guarded_sha = _artifact_access.guarded_sha
guarded_load = _artifact_access.guarded_load
guarded_bytes = _artifact_access.guarded_bytes
guarded_exists = _artifact_access.guarded_exists
absolute_file = _artifact_access.absolute_file
require_local_mode = _artifact_access.require_local_mode
scope_input = _artifact_access.scope_input
repo_read_excludes = _artifact_access.repo_read_excludes
run_local_path = _artifact_access.run_local_path
checked_local_artifact = _artifact_access.checked_local_artifact
canonical_run_artifact = _artifact_access.canonical_run_artifact
local_snapshot_source = _artifact_access.local_snapshot_source
snapshot_reads_pinned = _artifact_access.snapshot_reads_pinned
local_digest = _artifact_access.local_digest
store_bindings = _load_internal("store_bindings")
repo_history = _load_internal("repo_history")
review_decisions = _load_internal("review_decisions")
digest_module = _load_internal("digest")
completion = _load_internal("completion")
legacy_recovery = _load_internal("legacy_recovery")
slice_scheduling = _load_internal("slice_scheduling")
slice_coordination = _load_internal("slice_coordination")
contract_validation = _load_internal("contract_validation")
amendments = _load_internal("amendments")
history_audit = _load_internal("history_audit")
setup_replacement = _load_internal("setup_replacement")
predecessor_reservations = _load_internal("predecessor_reservations")
replacement_history = _load_internal("replacement_history")
slice_transition_module = _load_internal("slice_transition")
repo_transition_module = _load_internal("repo_transition")
repo_recovery = _load_internal("repo_recovery")
repo_recovery_evidence = _load_internal("repo_recovery_evidence")
_store_bindings = store_bindings.StoreBindings(state, store, _artifact_access)
excluded_guard = _store_bindings.excluded_guard
store_file = _store_bindings.store_file
validate_store_declarations = _store_bindings.validate_store_declarations
validate_store_roots = _store_bindings.validate_store_roots

# Why a phase ended; unknown is a legitimate answer and must never be inferred from duration.
END_REASONS = state.END_REASONS
timestamp = state.timestamp
UNSPECIFIED_DELIVERY = evidence_proofs.UNSPECIFIED_DELIVERY
VERSION = lifecycle_rules.VERSION
GATE_FIX_LIMIT = lifecycle_rules.GATE_FIX_LIMIT
TERMINAL = lifecycle_rules.TERMINAL
EDITS = lifecycle_rules.EDITS
TRANSITIONS = lifecycle_rules.TRANSITIONS
SLICE_TRANSITIONS = lifecycle_rules.SLICE_TRANSITIONS
REVIEW_FIX_BUDGET = lifecycle_rules.REVIEW_FIX_BUDGET
GATE_FIX_BUDGET = lifecycle_rules.GATE_FIX_BUDGET
SLICE_REVIEW_FIX_BUDGET = lifecycle_rules.SLICE_REVIEW_FIX_BUDGET
check_inputs = _load_internal("check_inputs")
deliverables = _load_internal("deliverables")
evidence_bindings = _load_internal("evidence_bindings")
execution_references = evidence_bindings.execution_references
delivery_scope = deliverables.delivery_scope
staged_deliverables = deliverables.staged_deliverables
deliverable_scope_record = deliverables.deliverable_scope_record
_check_inputs = check_inputs.CheckInputs(state, _artifact_access, _store_bindings, store, VERSION)
snapshot_inputs = _check_inputs.snapshot_inputs
check_inputs_unchanged = _check_inputs.check_inputs_unchanged
external_input_rows = _check_inputs.external_input_rows
before_check_inputs = _check_inputs.before_check_inputs
after_check_inputs = _check_inputs.after_check_inputs



def repo_recovery_access():
    return repo_recovery.RepoRecoveryAccess(
        END_REASONS=END_REASONS,
        VERSION=VERSION,
        absolute_file=absolute_file,
        bound=bound,
        check_input_status=check_input_status,
        check_repair_capsule=check_repair_capsule,
        contract=contract,
        digest=digest,
        event_manifest=event_manifest,
        guard_path=guard_path,
        guarded_exists=guarded_exists,
        guarded_load=guarded_load,
        guarded_names=guarded_names,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        history=history,
        in_scope=in_scope,
        inspect_failed_repo_retry=inspect_failed_repo_retry,
        manifest=manifest,
        pending_repo_recovery=pending_repo_recovery,
        prepare_repo_retry_continuation=prepare_repo_retry_continuation,
        prior_lifecycle_event=prior_lifecycle_event,
        read_policy=read_policy,
        repo_partial_recovery=repo_partial_recovery,
        repo_read_excludes=repo_read_excludes,
        repo_retry_continuation_declaration=repo_retry_continuation_declaration,
        repo_retry_dependency_snapshots=repo_retry_dependency_snapshots,
        require=require,
        require_no_retry_dependency_writers=require_no_retry_dependency_writers,
        require_unreserved=require_unreserved,
        review_budget_status=review_budget_status,
        run_local_evidence_path=run_local_evidence_path,
        scope_input=scope_input,
        seal_files=seal_files,
        sha=sha,
        source_names=source_names,
        state=state,
        timestamp=timestamp,
        validate_history=validate_history,
        validate_retry_dependencies=validate_retry_dependencies,
        validate_retry_predecessor_dependencies=validate_retry_predecessor_dependencies,
    )


def repo_recovery_evidence_access():
    return repo_recovery_evidence.RepoRecoveryEvidenceAccess(
        VERSION=VERSION,
        absolute_file=absolute_file,
        bound=bound,
        event_manifest=event_manifest,
        fix_amendment_records=fix_amendment_records,
        fresh=fresh,
        guarded_exists=guarded_exists,
        guarded_load=guarded_load,
        guarded_names=guarded_names,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        history=history,
        in_scope=in_scope,
        inspect_failed_repo_retry=inspect_failed_repo_retry,
        manifest=manifest,
        pending_repo_recovery=pending_repo_recovery,
        repo_partial_recovery=repo_partial_recovery,
        repo_retry_continuation_declaration=repo_retry_continuation_declaration,
        repo_retry_dependency_snapshots=repo_retry_dependency_snapshots,
        repo_retry_observation_paths=repo_retry_observation_paths,
        require=require,
        require_no_retry_dependency_writers=require_no_retry_dependency_writers,
        run_local_evidence_path=run_local_evidence_path,
        source_names=source_names,
        state=state,
        timestamp=timestamp,
        validate_retry_dependencies=validate_retry_dependencies,
        validate_retry_predecessor_dependencies=validate_retry_predecessor_dependencies,
    )



def repo_transition_access():
    return repo_transition_module.RepoTransitionAccess(
        EDITS=EDITS,
        GateFixLineage=GateFixLineage,
        REVIEW_FIX_BUDGET=REVIEW_FIX_BUDGET,
        TERMINAL=TERMINAL,
        TRANSITIONS=TRANSITIONS,
        VERSION=VERSION,
        absolute_file=absolute_file,
        accept_review_findings=accept_review_findings,
        applied_findings=applied_findings,
        apply_budget_grant=apply_budget_grant,
        assessment=assessment,
        author_identity_recovery=author_identity_recovery,
        bound=bound,
        budget_continuity=budget_continuity,
        capsule_handoff=capsule_handoff,
        check_event_seals=check_event_seals,
        check_gate_sources_current=check_gate_sources_current,
        check_related_budgets=check_related_budgets,
        check_seals=check_seals,
        check_set=check_set,
        check_slice_delivery=check_slice_delivery,
        checked_slice_schedule=checked_slice_schedule,
        contract=contract,
        deliverable_binding=deliverable_binding,
        event_manifest=event_manifest,
        extend_seals=extend_seals,
        fresh=fresh,
        gate_failure_proof=gate_failure_proof,
        guarded_load=guarded_load,
        guarded_history=guarded_history,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        has_bound_pre_review=has_bound_pre_review,
        history=history,
        manifest=manifest,
        match_delivery_reference=match_delivery_reference,
        matrix=matrix,
        pending_repo_recovery=pending_repo_recovery,
        phase_binding_recovery=phase_binding_recovery,
        preflight=preflight,
        prepare_slice_gate=prepare_slice_gate,
        prior_lifecycle_event=prior_lifecycle_event,
        read_policy=read_policy,
        recheck_pre_review=recheck_pre_review,
        repair_phase=repair_phase,
        repo_edits=repo_edits,
        repo_read_excludes=repo_read_excludes,
        require=require,
        require_unreserved=require_unreserved,
        requirement_amendment=requirement_amendment,
        review=review,
        review_budget=review_budget,
        review_source_matches=review_source_matches,
        scope_amendment=scope_amendment,
        scope_input=scope_input,
        slice_repair_recovery=slice_repair_recovery,
        slicer=slicer,
        source_names=source_names,
        stale_binding=stale_binding,
        state=state,
        successor_review_base=successor_review_base,
        successor_review_packet=successor_review_packet,
        transition_inputs=transition_inputs,
        validate_history=validate_history,
        validate_repo_finding_freshness=validate_repo_finding_freshness,
        validate_repo_partial_retry=validate_repo_partial_retry,
        validate_review_deferral=validate_review_deferral,
        validate_store_roots=validate_store_roots,
    )


def slice_transition_access():
    return slice_transition_module.SliceTransitionAccess(
        SLICE_REVIEW_FIX_BUDGET=SLICE_REVIEW_FIX_BUDGET,
        SLICE_TRANSITIONS=SLICE_TRANSITIONS,
        VERSION=VERSION,
        absolute_file=absolute_file,
        accept_review_findings=accept_review_findings,
        accepted_slices=accepted_slices,
        bound=bound,
        budget_continuity=budget_continuity,
        capsule_handoff=capsule_handoff,
        check_event_seals=check_event_seals,
        check_seals=check_seals,
        check_set=check_set,
        checked_slice_schedule=checked_slice_schedule,
        contract=contract,
        deliverable_binding=deliverable_binding,
        event_manifest=event_manifest,
        extend_seals=extend_seals,
        finding_proof=finding_proof,
        fresh=fresh,
        guarded_load=guarded_load,
        guarded_history=guarded_history,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        has_bound_pre_review=has_bound_pre_review,
        history=history,
        in_scope=in_scope,
        integration_checkpoint=integration_checkpoint,
        manifest=manifest,
        match_delivery_reference=match_delivery_reference,
        pending_repo_recovery=pending_repo_recovery,
        predecessor_provenance=predecessor_provenance,
        read_policy=read_policy,
        recheck_pre_review=recheck_pre_review,
        repo_read_excludes=repo_read_excludes,
        require=require,
        require_unreserved=require_unreserved,
        requirement_amendment_suffix=requirement_amendment_suffix,
        review=review,
        review_source_matches=review_source_matches,
        run_local_evidence_path=run_local_evidence_path,
        slice_matrix=slice_matrix,
        slice_only_review_base=slice_only_review_base,
        slicer=slicer,
        source_names=source_names,
        stale_binding=stale_binding,
        state=state,
        timestamp=timestamp,
        transition_inputs=transition_inputs,
        validate_review_deferral=validate_review_deferral,
    )



def setup_replacement_access():
    return setup_replacement.SetupReplacementAccess(
        GateFixLineage=GateFixLineage,
        VERSION=VERSION,
        absolute_file=absolute_file,
        budget_continuity=budget_continuity,
        check_gate_sources_current=check_gate_sources_current,
        checked_slice_schedule=checked_slice_schedule,
        contract=contract,
        declared_read_policy=declared_read_policy,
        guard_path=guard_path,
        guarded_bytes=guarded_bytes,
        guarded_exists=guarded_exists,
        guarded_load=guarded_load,
        guarded_names=guarded_names,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        json_bytes=json_bytes,
        publish_once=publish_once,
        read_policy=read_policy,
        require=require,
        reserve_predecessors=reserve_predecessors,
        setup_history=setup_history,
        state=state,
        successor_review_base=successor_review_base,
        validate_store_roots=validate_store_roots,
        with_read_policy=with_read_policy,
    )


def replacement_history_access():
    return replacement_history.ReplacementHistoryAccess(
        TERMINAL=TERMINAL,
        TRANSITIONS=TRANSITIONS,
        VERSION=VERSION,
        absolute_file=absolute_file,
        guard_path=guard_path,
        guarded_bytes=guarded_bytes,
        guarded_load=guarded_load,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        json_bytes=json_bytes,
        read_policy=read_policy,
        require=require,
        setup_history=setup_history,
        state=state,
        timestamp=timestamp,
        with_read_policy=with_read_policy,
    )


def predecessor_reservations_access():
    return predecessor_reservations.PredecessorReservationsAccess(
        GateFixLineage=GateFixLineage,
        VERSION=VERSION,
        absolute_file=absolute_file,
        applied_findings=applied_findings,
        audit_slice_history=audit_slice_history,
        bound=bound,
        budget_continuity=budget_continuity,
        checked_slice_schedule=checked_slice_schedule,
        collect_predecessor_scopes=collect_predecessor_scopes,
        collect_predecessor_telemetry=collect_predecessor_telemetry,
        event_manifest=event_manifest,
        guarded_bytes=guarded_bytes,
        guarded_exists=guarded_exists,
        guarded_history=guarded_history,
        guarded_load=guarded_load,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        in_scope=in_scope,
        json_bytes=json_bytes,
        legacy_repair_evidence=legacy_repair_evidence,
        manifest=manifest,
        predecessor_phases=predecessor_phases,
        read_policy=read_policy,
        reconcile_legacy_repair=reconcile_legacy_repair,
        replacement_chain=replacement_chain,
        repo_read_excludes=repo_read_excludes,
        require=require,
        run_local_evidence_path=run_local_evidence_path,
        slicer=slicer,
        source_names=source_names,
        state=state,
        timestamp=timestamp,
        validate_repo_finding_freshness=validate_repo_finding_freshness,
        validate_repo_partial_retry=validate_repo_partial_retry,
        with_read_policy=with_read_policy,
    )



def history_audit_access():
    return history_audit.HistoryAuditAccess(
        GateFixLineage=GateFixLineage,
        REVIEW_FIX_BUDGET=REVIEW_FIX_BUDGET,
        TERMINAL=TERMINAL,
        TRANSITIONS=TRANSITIONS,
        VERSION=VERSION,
        absolute_file=absolute_file,
        accept_review_findings=accept_review_findings,
        applied_findings=applied_findings,
        audit_review_deferral=audit_review_deferral,
        bound=bound,
        budget_continuity=budget_continuity,
        check_event_seals=check_event_seals,
        check_seals=check_seals,
        continuity_declarations=continuity_declarations,
        event_manifest=event_manifest,
        fix_amendment_records=fix_amendment_records,
        gate_budget_certificate=gate_budget_certificate,
        guard_path=guard_path,
        guarded_load=guarded_load,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        historical_budget_used=historical_budget_used,
        history=history,
        manifest=manifest,
        prior_lifecycle_event=prior_lifecycle_event,
        read_policy=read_policy,
        recorded_binding_recheck=recorded_binding_recheck,
        replacement_chain=replacement_chain,
        repo_history=repo_history,
        require=require,
        reserve_predecessors=reserve_predecessors,
        review_budget=review_budget,
        scope_amendment=scope_amendment,
        slice_repair_recovery=slice_repair_recovery,
        slicer=slicer,
        state=state,
        validate_repo_finding_freshness=validate_repo_finding_freshness,
        validate_repo_partial_retry=validate_repo_partial_retry,
        with_read_policy=with_read_policy,
    )


def amendments_access():
    return amendments.AmendmentsAccess(
        VERSION=VERSION,
        absolute_file=absolute_file,
        amended_dependency_bindings=amended_dependency_bindings,
        bound=bound,
        check_seals=check_seals,
        checked_slice_schedule=checked_slice_schedule,
        contract=contract,
        event_manifest=event_manifest,
        fresh=fresh,
        guard_path=guard_path,
        guarded_exists=guarded_exists,
        guarded_load=guarded_load,
        guarded_names=guarded_names,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        history=history,
        in_scope=in_scope,
        manifest=manifest,
        read_policy=read_policy,
        repo_read_excludes=repo_read_excludes,
        require=require,
        require_independent_checker=require_independent_checker,
        require_unreserved=require_unreserved,
        require_writable_run=require_writable_run,
        run_local_evidence_path=run_local_evidence_path,
        source_names=source_names,
        state=state,
        timestamp=timestamp,
        validate_fix_amendment_criteria=validate_fix_amendment_criteria,
        validate_fix_amendment_request=validate_fix_amendment_request,
        validate_history=validate_history,
    )



def contract_validation_access():
    return contract_validation.ContractAccess(
        GateFixLineage=GateFixLineage,
        VERSION=VERSION,
        absolute_file=absolute_file,
        budget_continuity=budget_continuity,
        check_command=check_command,
        check_related_budgets=check_related_budgets,
        checked_slice_schedule=checked_slice_schedule,
        continuity_declarations=continuity_declarations,
        continuity_history_seals=continuity_history_seals,
        contract_rules=contract_rules,
        delivery_scope=delivery_scope,
        fix_amendment_records=fix_amendment_records,
        guard_path=guard_path,
        guarded_exists=guarded_exists,
        guarded_sha=guarded_sha,
        history=history,
        legacy_repair_evidence=legacy_repair_evidence,
        read_policy=read_policy,
        replacement_chain=replacement_chain,
        require=require,
        require_local_mode=require_local_mode,
        requirement_amendment=requirement_amendment,
        sha=sha,
        slicer=slicer,
        state=state,
        store=store,
        store_file=store_file,
        successor_review_base=successor_review_base,
        unique_ids=unique_ids,
        validate_store_declarations=validate_store_declarations,
        with_read_policy=with_read_policy,
    )



def slice_coordination_access():
    return slice_coordination.SliceCoordinationAccess(
        SLICE_TRANSITIONS=SLICE_TRANSITIONS,
        VERSION=VERSION,
        absolute_file=absolute_file,
        applied_findings=applied_findings,
        audit_review_deferral=audit_review_deferral,
        bound=bound,
        carried_repo_scope=carried_repo_scope,
        check_accepted_delivery=check_accepted_delivery,
        check_event_seals=check_event_seals,
        check_seals=check_seals,
        checked_slice_schedule=checked_slice_schedule,
        contract=contract,
        event_manifest=event_manifest,
        fresh=fresh,
        gate_slice_histories=gate_slice_histories,
        guard_path=guard_path,
        guarded_load=guarded_load,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        has_bound_pre_review=has_bound_pre_review,
        history=history,
        in_scope=in_scope,
        integration_checkpoint=integration_checkpoint,
        integration_resume=integration_resume,
        manifest=manifest,
        prepare_slice_gate=prepare_slice_gate,
        read_policy=read_policy,
        recorded_binding_recheck=recorded_binding_recheck,
        recovery_reference=recovery_reference,
        require=require,
        require_unreserved=require_unreserved,
        requirement_amendment_suffix=requirement_amendment_suffix,
        review_source_matches=review_source_matches,
        scope_amendment=scope_amendment,
        seal_files=seal_files,
        slice_only_review_base=slice_only_review_base,
        slicer=slicer,
        source_names=source_names,
        state=state,
        timestamp=timestamp,
        with_read_policy=with_read_policy,
    )


def slice_scheduling_access():
    return slice_scheduling.SliceSchedulingAccess(
        GateFixLineage=GateFixLineage,
        SLICE_FIELDS=SLICE_FIELDS,
        VERSION=VERSION,
        absolute_file=absolute_file,
        accepted_slices=accepted_slices,
        batches=batches,
        bound=bound,
        carried_repo_scope=carried_repo_scope,
        check_seals=check_seals,
        checked_slice_schedule=checked_slice_schedule,
        contract=contract,
        deliverable_selection=deliverable_selection,
        delivery_scope=delivery_scope,
        event_manifest=event_manifest,
        fresh=fresh,
        guard_path=guard_path,
        guarded_bytes=guarded_bytes,
        guarded_load=guarded_load,
        guarded_names=guarded_names,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        in_scope=in_scope,
        manifest=manifest,
        predecessor_review_audit=predecessor_review_audit,
        read_policy=read_policy,
        repo_read_excludes=repo_read_excludes,
        require=require,
        require_carried_repo_owners=require_carried_repo_owners,
        require_unreserved=require_unreserved,
        scope_prefix=scope_prefix,
        scopes_overlap=scopes_overlap,
        seal_files=seal_files,
        slice_only_review_base=slice_only_review_base,
        slicer=slicer,
        source_names=source_names,
        state=state,
        timestamp=timestamp,
        unique_ids=unique_ids,
        validate_history=validate_history,
        with_read_policy=with_read_policy,
    )



def legacy_recovery_access():
    return legacy_recovery.LegacyRecoveryAccess(
        absolute_file=absolute_file,
        bound=bound,
        checked_slice_schedule=checked_slice_schedule,
        event_manifest=event_manifest,
        guarded_bytes=guarded_bytes,
        guarded_load=guarded_load,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        in_scope=in_scope,
        legacy_amended_scope=legacy_amended_scope,
        legacy_file_version=legacy_file_version,
        legacy_host_observation=legacy_host_observation,
        legacy_observed_versions=legacy_observed_versions,
        legacy_repair_author=legacy_repair_author,
        legacy_settlement_observation=legacy_settlement_observation,
        manifest=manifest,
        require=require,
        run_local_evidence_path=run_local_evidence_path,
        scope_amendment=scope_amendment,
        source_names=source_names,
        state=state,
        timestamp=timestamp,
        verify_legacy_host_signature=verify_legacy_host_signature,
    )


def require(value, message):
    state.require(value, message)


def unique_ids(entries, label):
    require(isinstance(entries, list), f"Missing {label}")
    ids = []
    for entry in entries:
        require(isinstance(entry, dict), f"Invalid {label} entry")
        state.text(entry.get("id"), label + " ID")
        ids.append(entry["id"])
    require(len(ids) == len(set(ids)), f"Duplicate {label} IDs")
    return set(ids)


def slice_capture_paths(value, repo, patterns):
    """Enumerate non-Git slice scope without opening excluded paths or following directories through symlinks."""
    root = guarded_resolve(value["repo_paths"][repo], value)
    tables = state.policy_tables(read_policy(value), pinned=True)
    names = source_names(value, repo)
    found = set()
    visited = set()
    for table in tables:
        if not table.root.is_relative_to(root):
            continue
        for exclusion in table.read_excludes:
            excluded = (table.root / exclusion).relative_to(root).as_posix()
            parts = excluded.split("/")
            ancestors = ["/".join(parts[:index]) for index in range(1, len(parts) + 1)]
            for pattern in patterns:
                prefix = "/".join(scope_prefix(pattern))
                require(not any(in_scope(path, [pattern], names) for path in ancestors)
                        and not (prefix and names.intersects(prefix, [excluded])),
                        "Slice write scope intersects read_excludes")

    def walk(directory):
        if directory in visited:
            return
        visited.add(directory)
        try:
            state.check_path_exclusions(directory, tables)
        except ValueError as error:
            if str(error) == "Path intersects read_excludes":
                return
            raise
        try:
            with state.open_directory(directory) as descriptor:
                with os.scandir(descriptor) as entries:
                    children = sorted(entry.name for entry in entries)
                for name in children:
                    path = directory / name
                    try:
                        state.check_path_exclusions(path, tables)
                    except ValueError as error:
                        if str(error) == "Path intersects read_excludes":
                            continue
                        raise
                    mode = os.stat(name, dir_fd=descriptor, follow_symlinks=False).st_mode
                    relative = path.relative_to(root).as_posix()
                    if stat.S_ISDIR(mode):
                        walk(path)
                    elif in_scope(relative, patterns, names):
                        found.add(relative)
        except FileNotFoundError:
            return

    for pattern in patterns:
        prefix = "/".join(scope_prefix(pattern))
        candidate = root / prefix if prefix else root
        if prefix and in_scope(prefix, [pattern], names):
            try:
                state.check_path_exclusions(candidate, tables)
                mode = state.capture_lstat(candidate).st_mode
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(mode):
                found.add(prefix)
                continue
        walk(candidate)
    return sorted(found)


def history_service():
    return history_reader.HistoryReader(state, _artifact_access, guarded_names)


def guarded_history(directory, value, *, pinned=False):
    return history_service().guarded_history(directory, value, pinned=pinned)


def history_snapshot(directory, value):
    return history_service().snapshot(directory, value)


def setup_history(contract_path, value, *, closed=False, require_telemetry=True, transaction_temp=None):
    return replacement_history.setup_history(contract_path, value, closed=closed, require_telemetry=require_telemetry, transaction_temp=transaction_temp, access=replacement_history_access())


def replacement_chain(value, contract_path, *, pending=None):
    return replacement_history.replacement_chain(value, contract_path, pending=pending, access=replacement_history_access())


def json_bytes(value):
    return (json.dumps(value, indent=2, ensure_ascii=True, sort_keys=True) + "\n").encode()


def publish_once(path, payload, value, *, temporary_path=None):
    policies = read_policy(value)
    path = state.guard_excluded_paths(path.absolute(), policies, pinned=bool(policies))
    temporary = state.guard_excluded_paths(temporary_path or path.parent / (".setup-replacement-" + secrets.token_hex(16)),
                                           policies, pinned=bool(policies))
    require(temporary.parent == path.parent, "Temporary file must share the destination directory")
    parent_path = guarded_resolve(path.parent, value)
    state.publish_once(parent_path / path.name, lambda handle: handle.write(payload), pinned=True,
                       temporary_path=parent_path / temporary.name, sync=True)


def mark_work_started(contract_path, repo=None):
    """Record that an external helper may perform work after releasing the run lock."""
    initial = state.load(contract_path)
    require(isinstance(initial, dict), "Invalid contract")
    root = guarded_resolve(contract_path, initial).parent
    state.guard_excluded_paths(root, read_policy(initial), pinned=bool(read_policy(initial)))
    with ExitStack() as stack:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        stack.callback(fcntl.flock, fd, fcntl.LOCK_UN)
        value = guarded_load(contract_path, initial)
        require(value == initial, "Contract changed while acquiring the run lock")
        require_slicer_work(contract_path, value)
        closure = state.guard_excluded_paths(root / "setup-replacement.json", read_policy(value),
                                             pinned=bool(read_policy(value)))
        require(not guarded_exists(closure, value), "This setup run has been replaced")
        require_unreserved(value, contract_path, repo)
        marker = state.guard_excluded_paths(root / "activity-started.json", read_policy(value),
                                            pinned=bool(read_policy(value)))
        if not guarded_exists(marker, value):
            publish_once(marker, json_bytes({"schema_version": VERSION, "run_id": value.get("run_id", root.name),
                                             "contract_sha256": guarded_sha(contract_path, value)}), value)


@contextmanager
def prepare_run_artifact(contract_path, repo=None):
    value = state.load(contract_path)
    root = guarded_resolve(contract_path, value).parent
    policies = read_policy(value)
    state.guard_excluded_paths(root, policies, pinned=bool(policies))
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        current = guarded_load(contract_path, value)
        require(current == value, "Contract changed while acquiring the run lock")
        require_slicer_work(contract_path, value)
        require(not guarded_exists(root / "setup-replacement.json", value), "This setup run has been replaced")
        require_unreserved(value, contract_path, repo)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def require_unreserved(value, contract_path, repo=None):
    repos = [repo] if repo else value.get("repos", [])
    root = guarded_resolve(contract_path, value).parent
    for name in repos:
        state.relative_path(name)
        path = state.guard_excluded_paths(root / name / "successor-reservation.json",
                                          read_policy(value), pinned=bool(read_policy(value)))
        require(not guarded_exists(path, value), "Predecessor has been reserved for a successor")


def require_slicer_work(contract_path, value):
    path = Path(contract_path)
    policies = read_policy(value)
    if value.get("workflow") == "ship" and "slicer_draft" not in value:
        slicer.validate_binding(state, path, value, policies)
    slicer.require_setup(state, path, value, policies)


def legacy_repair_evidence(value, references, checked_inputs=None, *, verify_observations=False):
    return legacy_recovery.legacy_repair_evidence(value, references, checked_inputs, verify_observations=verify_observations, access=legacy_recovery_access())


def legacy_file_version(version):
    return legacy_recovery.legacy_file_version(version, access=legacy_recovery_access())


def legacy_observed_versions(observation, anchor, names):
    return legacy_recovery.legacy_observed_versions(observation, anchor, names, access=legacy_recovery_access())


def verify_legacy_host_signature(old, data, recorder, reference, signers, checked_inputs):
    return legacy_recovery.verify_legacy_host_signature(old, data, recorder, reference, signers, checked_inputs, access=legacy_recovery_access())


def legacy_host_observation(old, repo, root, declaration, pair, history_seals, signers, checked_inputs):
    return legacy_recovery.legacy_host_observation(old, repo, root, declaration, pair, history_seals, signers, checked_inputs, access=legacy_recovery_access())


def legacy_settlement_observation(record, old, repo, terminal, accounted, accounted_hash, after_at, signers, checked_inputs):
    return legacy_recovery.legacy_settlement_observation(record, old, repo, terminal, accounted, accounted_hash, after_at, signers, checked_inputs, access=legacy_recovery_access())


def legacy_repair_author(old, repo, slice_id, root, current, attempt, checked_inputs):
    return legacy_recovery.legacy_repair_author(old, repo, slice_id, root, current, attempt, checked_inputs, access=legacy_recovery_access())


def legacy_amended_scope(source, old, repo, events, anchor_path, accounted, checked_inputs):
    return legacy_recovery.legacy_amended_scope(source, old, repo, events, anchor_path, accounted, checked_inputs, access=legacy_recovery_access())


def reconcile_legacy_repair(record, old, repo, source, contract_hash, scopes, phase_pairs, phase_seals, histories, signers, checked_inputs):
    return legacy_recovery.reconcile_legacy_repair(record, old, repo, source, contract_hash, scopes, phase_pairs, phase_seals, histories, signers, checked_inputs, access=legacy_recovery_access())


def collect_predecessor_scopes(draft, new_path, policy_value, lineage_cache, diagnostics, budget_results, direct_only):
    return predecessor_reservations.collect_predecessor_scopes(draft, new_path, policy_value, lineage_cache, diagnostics, budget_results, direct_only, access=predecessor_reservations_access())


def collect_predecessor_telemetry(source, old, repo, checked_inputs, checked_dirs, diagnostics):
    return predecessor_telemetry.collect_predecessor_telemetry(
        source, old, repo, checked_inputs, checked_dirs, diagnostics,
        read_bytes=guarded_bytes, read_sha=guarded_sha, list_names=guarded_names,
        require=require, version=VERSION, slicer_prefix=slicer.PREFIX)


def reserve_predecessors(draft, new_path, successor_hash, policy_value, *, lineage_cache=None, diagnostics=None, checked_inputs=None, budget_results=None, audit_only=False, direct_only=False, checked_dirs=None):
    return predecessor_reservations.reserve_predecessors(draft, new_path, successor_hash, policy_value, lineage_cache=lineage_cache, diagnostics=diagnostics, checked_inputs=checked_inputs, budget_results=budget_results, audit_only=audit_only, direct_only=direct_only, checked_dirs=checked_dirs, access=predecessor_reservations_access())


def replace_setup(contract_path, draft_path, reason, *, bootstrap_policy, check=False, expected_check=None, policy_sha256=None, policy_path=None, excluded_related_runs=(), legacy_recovery=()):
    return setup_replacement.replace_setup(contract_path, draft_path, reason, bootstrap_policy=bootstrap_policy, check=check, expected_check=expected_check, policy_sha256=policy_sha256, policy_path=policy_path, excluded_related_runs=excluded_related_runs, legacy_recovery=legacy_recovery, access=setup_replacement_access())


def scope_amendment(contract_path, value, repo, path, events, initial):
    return amendments.scope_amendment(contract_path, value, repo, path, events, initial, access=amendments_access())


def requirement_amendment(value, contract_path, path, previous_path):
    return amendments.requirement_amendment(value, contract_path, path, previous_path, access=amendments_access())


def validate_fix_amendment_criteria(value, criteria):
    return contract_rules.validate_fix_amendment_criteria(value, criteria, state=state, unique_ids=unique_ids)


def validate_fix_amendment_request(contract_path, value, approval, previous_sha256):
    return amendments.validate_fix_amendment_request(contract_path, value, approval, previous_sha256, access=amendments_access())


def fix_amendment_records(contract_path, value):
    return amendments.fix_amendment_records(contract_path, value, access=amendments_access())


def register_fix_amendment(contract_path, approval):
    return amendments.register_fix_amendment(contract_path, approval, access=amendments_access())


def requirement_amendment_suffix(value, criterion_id):
    return amendments.requirement_amendment_suffix(value, criterion_id, access=amendments_access())


def amended_dependency_bindings(value, repo, record, criterion, *, historical=False):
    return amendments.amended_dependency_bindings(value, repo, record, criterion, historical=historical, access=amendments_access())


def bind_amended_dependencies(value, repo, record, criterion):
    return amendments.bind_amended_dependencies(value, repo, record, criterion, access=amendments_access())


def amended_execution_binding(value, repo, record, criterion, *, historical=False):
    return amendments.amended_execution_binding(value, repo, record, criterion, historical=historical, access=amendments_access())


def amended_static_binding(value, repo, record, criterion, *, historical=False):
    return amendments.amended_static_binding(value, repo, record, criterion, historical=historical, access=amendments_access())


def require_independent_checker(value, agent_id):
    """Reject a checker who authored repository or slice implementation in this run."""
    state.text(agent_id, "checker agent ID")
    root = Path(value["_contract_path"]).parent
    authors = set()
    for repo in value["repos"]:
        directory = root / repo
        histories = [directory]
        slices = directory / "slices"
        if guarded_exists(slices, value):
            histories.extend(slices / name for name in guarded_names(slices, value)
                             if guard_path(slices / name, value).is_dir())
        for item in histories:
            for _, _, event in history(item, value):
                for field in ("original_agent_id", "current_author_agent_id", "author_agent_id"):
                    if event.get(field):
                        authors.add(event[field])
                slice_authors = event.get("slice_authors", {})
                if isinstance(slice_authors, dict):
                    authors.update(author for author in slice_authors.values() if isinstance(author, str))
    require(agent_id not in authors, "Checker must be independent of every implementation author")


def continuity_declarations(value, *, historical=False):
    return continuity_service().continuity_declarations(value, historical=historical)


def contract(path, *, draft=None, pending_replacement=None, inherited_policy=(), excluded_related_runs=(), related_inputs=None, lineage_cache=None, slicer_draft=False):
    return contract_validation.contract(path, draft=draft, pending_replacement=pending_replacement, inherited_policy=inherited_policy, excluded_related_runs=excluded_related_runs, related_inputs=related_inputs, lineage_cache=lineage_cache, slicer_draft=slicer_draft, access=contract_validation_access())


def check_command(entry):
    """Canonical command identity: argv is quoted exactly once, so no outer shell can re-expand it."""
    if "argv" in entry:
        return shlex.join(entry["argv"])
    state.text(entry.get("command"), "check command")
    return entry["command"]


def spec(value, repo, identifier):
    for item in value["criteria"]:
        if item["id"] == identifier and repo in item["repos"]:
            return item
    for group in ("required_gates", "pre_review_checks", "preflight_checks"):
        for item in value[group][repo]:
            if item["id"] == identifier:
                return item
    for item in value.get("prerequisites", []):
        if item["id"] == identifier and item["repo"] == repo:
            return item
    raise ValueError(f"Unknown criterion/check ID: {repo}/{identifier}")


def manifest(value, repo, path):
    result = state.checked_manifest(absolute_file(path, value), loader=lambda item: guarded_load(item, value))
    require(result["repo_path"] == str(guard_path(value["repo_paths"][repo], value).resolve()), "Wrong manifest repo")
    return result


def fresh(value, repo, path, scope, excludes=()):
    recorded = manifest(value, repo, path)
    read_excludes = repo_read_excludes(value, repo)
    state.match_source(recorded, state.capture(value["repo_paths"][repo], scope, excludes, read_excludes,
                                             policies=read_policy(value)), read_excludes)
    return recorded


def source_names(value, repo):
    return state.PathNames(guard_path(value["repo_paths"][repo], value).resolve(), repo_read_excludes(value, repo))


def event_manifest(value, repo, event):
    source = manifest(value, repo, event["source_manifest"])
    require(source["fingerprint"] == event["source_fingerprint"], "Source manifest does not match state fingerprint")
    return source


def review_source_matches(value, repo, previous, events, final):
    fingerprint = previous.get("review_fingerprint")
    if fingerprint == final["fingerprint"]:
        return True
    for _, _, event in reversed(events):
        if (event["status"] in {"reviewed", "reviewed-with-findings"}
                and event.get("review_path") == previous.get("review_path")
                and event.get("source_fingerprint") == fingerprint):
            return state.same_source(event_manifest(value, repo, event), final,
                                     repo_read_excludes(value, repo))
    return False


def deliverable_service():
    return deliverables.Deliverables(state, _artifact_access, _store_bindings, store, VERSION,
                                     bound, unique_ids, artifact_reference)


def deliverable_selection(value, repo, slice_item=None, criterion_ids=None):
    return deliverables.deliverable_selection(value, repo, slice_item, criterion_ids, require=require)


def snapshot_deliverables(contract_path, repo, out_dir, criterion_ids=None, *, slice_item=None):
    value = contract(contract_path)
    require_unreserved(value, contract_path, repo)
    return deliverable_service().snapshot_deliverables(value, repo, out_dir, criterion_ids, slice_item=slice_item)


def artifact_reference(path, value=None):
    return {"path": str(path), "sha256": guarded_sha(path, value)}


def evidence_binding_service():
    return evidence_bindings.EvidenceBindings(state, _artifact_access, _check_inputs, check_command, bound,
                                               guarded_sha, guarded_load)


def checked_reference(value, reference):
    return evidence_binding_service().checked_reference(value, reference)


def validate_input_binding(value, repo, record, *, historical=False):
    return evidence_binding_service().validate_input_binding(value, repo, record, historical=historical)


def read_deliverable_manifest(value, repo, path, *, slice_item=None, criterion_ids=None):
    return deliverable_service().read_deliverable_manifest(value, repo, path, slice_item=slice_item,
                                                           criterion_ids=criterion_ids)


def validate_deliverable_row(value, entry, row, *, historical=False):
    return deliverable_service().validate_deliverable_row(value, entry, row, historical=historical)


def validate_deliverables(value, repo, path, criterion_ids=None, *, slice_item=None, historical=False):
    return deliverable_service().validate_deliverables(value, repo, path, criterion_ids, slice_item=slice_item,
                                                        historical=historical)


def deliverable_binding(value, repo, path, *, slice_item=None):
    return deliverable_service().deliverable_binding(value, repo, path, slice_item=slice_item)


def validate_delivery_reference(value, repo, record, *, historical=False):
    reference = record.get("deliverable_binding")
    if reference is None:
        return
    path = checked_reference(value, reference)
    require(str(path) in record["artifact_paths"], "Deliverable manifest must be sealed in evidence")
    scope = guarded_load(path, value).get("scope")
    require(isinstance(scope, dict), "Evidence needs a staged deliverable manifest")
    item = None
    if scope.get("scope") == "slice":
        item = selected_slice(value, repo, scope.get("slice_id"), value["slice_schedules"][repo]["path"])
    validate_deliverables(value, repo, str(path), slice_item=item, historical=historical)


def match_delivery_reference(record, expected):
    return evidence_binding_service().match_delivery_reference(record, expected)


def bound(value, repo, record):
    require(isinstance(record, dict), "Bound artifact must be an object")
    require(record.get("schema_version") == VERSION and record.get("run_id") == value["run_id"]
            and record.get("repo") == repo, "Wrong artifact version/run/repo")


def seal_files(paths, value=None):
    return {str(absolute_file(p, value)): (guarded_sha(p, value) if value is not None else sha(p)) for p in paths}


def extend_seals(value, previous, paths, delivery):
    additions = seal_files(paths, value)
    if delivery is not None:
        require(additions.get(delivery["path"]) == delivery["sha256"], "Deliverable manifest changed during validation")
    prior = previous.get("artifact_hashes", {})
    if value.get("external_stores") or staged_deliverables(value, previous.get("repo")):
        root = Path(value["_contract_path"]).parent
        require(all(prior.get(path, digest) == digest for path, digest in additions.items()
                    if Path(path).is_relative_to(root)), "Previously sealed run artifact changed during validation")
    return {**prior, **additions}


def check_seals(seals, value, *, verified=None):
    for path, expected in seals.items():
        if verified is not None and path in verified:
            require(verified[path] == expected, f"Conflicting immutable artifact seals: {path}")
            continue
        source = absolute_file(path, value)
        require((guarded_sha(source, value) if value is not None else sha(source)) == expected,
                f"Immutable artifact changed: {path}")
        if verified is not None:
            verified[path] = expected


def check_event_seals(value, repo, event, inherited_seals=None, *, verified=None):
    """Keep proof files immutable while source snapshots advance through authorized edits."""
    seals = event.get("artifact_hashes", {})
    source_manifest_path = event.get("source_manifest")
    if not source_manifest_path:
        check_seals(seals, value, verified=verified)
        return list(seals)

    historical = manifest(value, repo, source_manifest_path)
    names = source_names(value, repo)
    repo_root = names.root
    historical_files = historical["files"]
    inherited_seals = inherited_seals or {}
    immutable = {}
    for path, expected in seals.items():
        if (verified is not None and verified.get(path) == expected
                and inherited_seals.get(path) == expected):
            # The prior event already binds the path, including when it later
            # enters source scope. A fresh guarded hash still runs at the barrier.
            immutable[path] = expected
            continue
        candidate = guarded_resolve(path, value)
        if not candidate.is_relative_to(repo_root):
            immutable[path] = expected
            continue
        relative = candidate.relative_to(repo_root).as_posix()

        source_entry = historical_files.get(relative)
        if source_entry is None:
            candidates = {p: record for p, record in historical_files.items()
                          if state.spelling_key(p) == state.spelling_key(relative)}
            if candidates:
                source_entry = names.files(candidates).get(names.key(relative))
        if source_entry and source_entry.get("kind") == "file" and source_entry.get("sha256"):
            historically_bound = source_entry["sha256"] == expected
            inherited_bound = inherited_seals.get(path) == expected
            require(historically_bound or inherited_bound,
                    f"Source artifact seal does not match its historical manifest or prior state: {path}")
            continue
        immutable[path] = expected

    check_seals(immutable, value, verified=verified)
    return list(immutable)


def execution_binding(record, value=None):
    return evidence_binding_service().execution_binding(record, value)


def evidence_proof_service():
    access = evidence_proofs.EvidenceProofAccess(
        unique_ids=unique_ids,
        spec=spec,
        check_command=check_command,
        check_seals=check_seals,
        requirement_amendment_suffix=requirement_amendment_suffix,
        amended_execution_binding=amended_execution_binding,
        amended_static_binding=amended_static_binding,
        validate_delivery_reference=validate_delivery_reference,
        capture_policy=capture_policy,
        manifest=manifest,
        fresh=fresh,
        event_manifest=event_manifest,
        bound=bound)
    return evidence_proofs.EvidenceProofs(state, _artifact_access, evidence_binding_service(), access)


def proof(value, repo, path, final, identifier, producer=None, expected_status="passed", *, historical_seals=None,
          delivery=UNSPECIFIED_DELIVERY):
    return evidence_proof_service().proof(value, repo, path, final, identifier, producer, expected_status,
                                          historical_seals=historical_seals, delivery=delivery)


def gate_failure_proof(value, repo, path, previous, *, historical_seals=None):
    return evidence_proof_service().gate_failure_proof(value, repo, path, previous, historical_seals=historical_seals)


def finding_proof(value, repo, path, final, identifier, kind, historical_seals=None):
    return evidence_proof_service().finding_proof(value, repo, path, final, identifier, kind, historical_seals)


def applied_findings(value, repo, path, review_path, final, historical_seals=None):
    return evidence_proof_service().applied_findings(value, repo, path, review_path, final, historical_seals)


def check_set(value, repo, group, paths, final, *, delivery=UNSPECIFIED_DELIVERY):
    return evidence_proof_service().check_set(value, repo, group, paths, final, delivery=delivery)


def has_bound_pre_review(value, repo):
    return staged_deliverables(value, repo) or any(
        check.get("external_input_stores") for check in value["pre_review_checks"][repo])


def has_bound_gates(value, repo):
    return has_bound_pre_review(value, repo) or any(
        check.get("external_input_stores") for check in value["required_gates"][repo])


def recheck_pre_review(value, repo, event, final, delivery):
    if has_bound_pre_review(value, repo):
        return check_set(value, repo, "pre_review_checks", event.get("pre_review_evidence_paths"), final,
                         delivery=delivery)
    return []


def stale_binding(value, repo, event, *, slice_item=None):
    if not (has_bound_pre_review(value, repo) if slice_item is not None else has_bound_gates(value, repo)):
        return False
    try:
        delivery, _ = deliverable_binding(value, repo, event.get("deliverable_manifest_path"), slice_item=slice_item)
        recheck_pre_review(value, repo, event, event_manifest(value, repo, event), delivery)
        if slice_item is None:
            check_slice_delivery(value, repo, event.get("slice_gate_path"), event.get("deliverable_manifest_path"))
            for proof_path in event.get("gate_evidence_paths", []):
                proof_record = guarded_load(absolute_file(proof_path, value), value)
                validate_input_binding(value, repo, proof_record)
    except (OSError, ValueError):
        return True
    return False


def recorded_binding_recheck(value, repo, event, previous, *, slice=False):
    if event.get("status") != "edited-unverified" or event.get("action") != "binding-recheck":
        return False
    allowed = {"pre-review-passed", "reviewed"} if slice else {"pre-review-passed", "reviewed", "gates-passed", "verified"}
    require(previous.get("status") in allowed and not previous.get("review_acceptance_path")
            and (has_bound_pre_review(value, repo) if slice else has_bound_gates(value, repo)),
            "Invalid historical binding recheck boundary")
    require(state.same_source(event_manifest(value, repo, previous), event_manifest(value, repo, event),
                              repo_read_excludes(value, repo)), "Historical binding recheck changed source")
    return True


def check_delivery(value, repo, group, path=None, *, slice_item=None):
    if group == "preflight_checks":
        require(path is None and slice_item is None, "Preflight has no deliverable scope")
        return None
    if group == "required_gates":
        require(slice_item is None, "Required gates apply to the whole repo")
        if has_bound_pre_review(value, repo):
            events = history(Path(value["_contract_path"]).parent / repo, value)
            require(events and events[-1][2]["status"] in {"reviewed", "reviewed-with-findings", "gates-passed"},
                    "Required gates need current whole-repo review")
            latest = events[-1][2]
            expected = latest.get("deliverable_manifest_path")
            require(path is None or path == expected, "Required gates need the reviewed deliverable manifest")
            checked = guarded_load(absolute_file(latest["review_path"], value), value)
            reference, _ = deliverable_binding(value, repo, expected)
            if reference is not None:
                match_delivery_reference(checked, reference)
                require(latest.get("artifact_hashes", {}).get(expected) == reference["sha256"],
                        "Reviewed deliverable manifest seal changed")
            recheck_pre_review(value, repo, latest, event_manifest(value, repo, latest), reference)
            check_slice_delivery(value, repo, latest.get("slice_gate_path"), expected)
            return reference
    if path is not None or staged_deliverables(value, repo):
        return deliverable_binding(value, repo, path, slice_item=slice_item)[0]
    return None


def preflight(value, repo, path, initial):
    result = guarded_load(absolute_file(path, value), value)
    bound(value, repo, result)
    require(result.get("status") in {"passed", "blocked"}, "Invalid preflight status")
    sealed = [path]
    if result["status"] == "passed":
        sealed += check_set(value, repo, "preflight_checks", result.get("evidence_paths"), initial)
        for item in value.get("prerequisites", []):
            if item["repo"] == repo:
                require(item["evidence_paths"], "Missing prerequisite evidence")
                sealed += proof(value, repo, item["evidence_paths"][-1], initial,
                                item["id"], "orchestrator")
    else:
        state.text(result.get("reason"), "preflight blocker")
    return result, sealed


def criteria_for(value, repo):
    return [x for x in value["criteria"] if repo in x["repos"] and x["mandatory"]
            and x.get("assessment_repo", repo) == repo]


def matrix(value, repo, path, final):
    record = guarded_load(absolute_file(path, value), value)
    bound(value, repo, record)
    entries = record.get("criteria")
    require(isinstance(entries, list), "Missing completion matrix")
    ids = [e.get("criterion_id") for e in entries]
    require(len(set(ids)) == len(ids), "Duplicate matrix criteria")
    required = {c["id"] for c in criteria_for(value, repo)}
    require(required <= set(ids), "Incomplete implementation matrix")
    sealed = [path]
    for entry in entries:
        spec(value, repo, entry["criterion_id"])
        require(entry.get("status") in {"verified", "unverified"}, "Invalid matrix status")
        for field in ("implementation", "assertion", "reason"):
            state.text(entry.get(field), "matrix " + field)
        require(isinstance(entry.get("evidence_paths"), list), "Missing matrix evidence list")
        if entry["status"] == "verified":
            require(entry["evidence_paths"], "Verified matrix row lacks proof")
        for evidence_path in entry["evidence_paths"]:
            evidence_status = guarded_load(absolute_file(evidence_path, value), value).get("status")
            if entry["status"] == "verified":
                evidence_status = "passed"
            require(evidence_status in {"passed", "failed", "unverified"}, "Invalid evidence status")
            sealed += proof(value, repo, evidence_path, final, entry["criterion_id"], expected_status=evidence_status)
    return sealed


def submission_evidence_errors(value, repo, path, final, key):
    record = guarded_load(absolute_file(path, value), value)
    bound(value, repo, record)
    entries = record.get(key)
    require(isinstance(entries, list), "Missing matrix rows")
    errors = []
    for entry in entries:
        identifier = entry.get("criterion_id")
        try:
            spec(value, repo, identifier)
            paths = entry.get("evidence_paths")
            require(isinstance(paths, list), "Missing matrix evidence list")
            require(entry.get("status") != "verified" or paths, "Verified matrix row lacks proof")
        except (ValueError, TypeError, KeyError) as error:
            errors.append(f"{identifier}: {error}")
            continue
        for path in paths:
            try:
                status = guarded_load(absolute_file(path, value), value).get("status")
                if entry.get("status") == "verified":
                    status = "passed"
                require(status in {"passed", "failed", "unverified"}, "Invalid evidence status")
                proof(value, repo, path, final, identifier, expected_status=status)
            except (ValueError, TypeError, KeyError, OSError) as error:
                errors.append(f"{identifier} / {path}: {error}")
    return errors


def review(value, repo, path, final, scope, prior_paths, run_root=None, evidence_seals=None):
    result = guarded_load(absolute_file(path, value), value)
    bound(value, repo, result)
    prior = [guarded_load(absolute_file(p, value), value) for p in prior_paths]
    state.findings(result, repo, result.get("round"), final, prior)
    require(result.get("accepted") is True, "Review was not accepted on stable source")
    coverage = result["coverage"]
    reads, skips = coverage["read"], coverage["skipped"]
    require(all(isinstance(p, str) for p in reads), "Coverage read entries must be paths")
    for entry in skips:
        require(isinstance(entry, dict), "Skipped coverage needs path/reason")
        state.relative_path(entry.get("path"))
        state.text(entry.get("reason"), "skipped coverage reason")
    for p in reads:
        state.relative_path(p)
    covered = reads + [e["path"] for e in skips]
    require(len(set(covered)) == len(covered), "Duplicate review coverage")
    names = source_names(value, repo)
    scope_keys = names.keys(scope)
    require(scope_keys <= names.keys(covered), "Review omits scoped paths")
    passes = coverage.get("mandatory_passes")
    unique_ids(passes, "mandatory passes")
    require(set(value["required_passes"][repo]) <= {p["id"] for p in passes}, "Missing rubric pass")
    for item in passes:
        require(item.get("status") in {"inspected", "not-applicable"}, "Invalid rubric pass")
        state.text(item.get("reason"), "rubric pass reason")
        require(isinstance(item.get("sites"), list), "Rubric pass needs sites")
        if item["status"] == "inspected":
            require(item["sites"], "Inspected pass has no sites")
    sealed = [path]
    old = {f["id"] for f in prior[-1]["findings"]} if prior else set()
    current = {f["id"] for f in result["findings"]}
    dispositions = result.get("dispositions", [])
    ids = [d.get("id") for d in dispositions]
    require(len(set(ids)) == len(ids) and set(ids) == old - current, "Missing closed-finding adjudication")
    for item in dispositions:
        require(item.get("status") in {"resolved", "dismissed"}, "Invalid finding disposition")
        state.text(item.get("reason"), "finding disposition reason")
        require(item.get("evidence_paths"), "Disposition requires evidence")
        original = next(f for f in prior[-1]["findings"] if f["id"] == item["id"])
        kind = original["verification_kind"] if item["status"] == "resolved" else "static"
        for p in item["evidence_paths"]:
            sealed += finding_proof(value, repo, p, final, item["id"], kind)
    for item in result["findings"]:
        require(item.get("verification_kind") in {"static", "empirical"}, "Finding lacks verification kind")
        if names.key(item["file"]) not in scope_keys:
            require(run_root is not None and result.get("finding_path_root") == str(run_root),
                    "Finding must anchor scoped cause or sealed run-local evidence")
            anchor = guarded_resolve(run_root / item["file"], value)
            require(anchor.is_relative_to(run_root) and str(anchor) in (evidence_seals or {}),
                    "Finding evidence anchor must be a previously sealed run-local artifact")
            require(absolute_file(anchor, value) and guarded_sha(anchor, value) == evidence_seals[str(anchor)],
                    "Finding evidence anchor seal mismatch")
            sealed.append(str(anchor))
        for identifier in item["criterion_ids"]:
            spec(value, repo, identifier)
    return result, sealed


def assessment(value, repo, path, final, initial=None, *, delivery=None):
    result = guarded_load(absolute_file(path, value), value)
    bound(value, repo, result)
    if delivery is not None:
        match_delivery_reference(result, delivery)
    delivered_criteria = {identifier for entry in value.get("deliverables", {}).get(repo, [])
                          for identifier in entry["criterion_ids"]}
    allowed = {"checker"} if value["workflow"] == "ship" else {"checker", "orchestrator"}
    require(result.get("producer") in allowed, "Acceptance cannot be self-certified by implementer")
    require(result.get("requirements_match") is True, "Approved requirements not semantically confirmed")
    required_ids = {criterion["id"] for criterion in criteria_for(value, repo)}
    fix_additions = [addition for addition in value.get("_fix_amendments", [])
                     if required_ids & {criterion["id"] for criterion in addition["criteria"]}]
    if fix_additions:
        require(result.get("producer") == "checker", "Added requirements need an independent checker")
        require(result.get("fix_requirement_amendment_sha256s") == [item["sha256"] for item in fix_additions],
                "Checker assessment does not bind all applicable requirement amendments")
        phase_id = result.get("checker_phase_id")
        require(isinstance(phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id),
                "Added requirements need a checker phase")
        root = Path(value["_contract_path"]).parent
        start_path = root / "telemetry" / f"{phase_id}-start.json"
        end_path = root / "telemetry" / f"{phase_id}-end.json"
        start = guarded_load(absolute_file(start_path, value), value)
        end = guarded_load(absolute_file(end_path, value), value)
        require(start.get("phase") == end.get("phase") == "checker"
                and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                and end.get("status") == "passed" and end.get("start_sha256") == guarded_sha(start_path, value)
                and start.get("run_id") == end.get("run_id") == value["run_id"]
                and start.get("repo") == end.get("repo") == repo
                and set(result["fix_requirement_amendment_sha256s"]) <= set(start.get("fix_amendment_sha256s", []))
                and end.get("checkpoint_path") == str(absolute_file(path, value))
                and end.get("checkpoint_sha256") == guarded_sha(path, value)
                and isinstance(end.get("agent_id"), str) and bool(end["agent_id"].strip()),
                "Checker phase does not bind the assessment")
        require_independent_checker(value, end["agent_id"])
        handoff = start.get("fix_checker_evidence_hashes")
        require(isinstance(handoff, dict), "Checker phase lacks evidence handoff")
        for row in result.get("criteria", []):
            for evidence_path in row.get("evidence_paths", []):
                evidence = absolute_file(evidence_path, value)
                require(handoff.get(str(evidence)) == guarded_sha(evidence, value),
                        "Checker did not inspect the recorded evidence")
        checker_state = start.get("fix_checker_state")
        require(isinstance(checker_state, dict)
                and checker_state.get("source_fingerprint") == final["fingerprint"],
                "Checker inspected a different source")
        checker_state_path = run_local_evidence_path(checker_state.get("path"), root, value, "Checker state")
        require(checker_state_path.parent == root / repo
                and guarded_sha(checker_state_path, value) == checker_state.get("sha256")
                and any(candidate == checker_state_path for _, candidate, _ in history(root / repo, value)),
                "Checker state binding changed")
    if value.get("_amendment"):
        require(result.get("amendment_sha256") == value["_amendment"]["sha256"],
                "Checker must independently assess the amended requirement")
    rows = result.get("criteria", [])
    ids = [r.get("criterion_id") for r in rows]
    require(len(set(ids)) == len(ids), "Duplicate acceptance assessments")
    require({c["id"] for c in criteria_for(value, repo)} <= set(ids), "Missing acceptance assessment")
    sealed = [path] + ([str(start_path), str(end_path), str(checker_state_path)] if fix_additions else [])
    for row in rows:
        spec(value, repo, row["criterion_id"])
        require(row.get("implementation") == "met" and row.get("verification") == "verified",
                "Acceptance criterion not met and verified")
        state.text(row.get("reason"), "acceptance reasoning")
        require(row.get("evidence_paths"), "Missing acceptance proof")
        for p in row["evidence_paths"]:
            if value["workflow"] == "fix" and row["criterion_id"] in value["acceptance"]["criterion_ids"]:
                require(guarded_load(absolute_file(p, value), value).get("scenario")
                        == value["acceptance"]["original_scenario"],
                        "Acceptance check exercised a different original scenario")
            sealed += proof(value, repo, p, final, row["criterion_id"], delivery=(
                delivery if delivery is not None and row["criterion_id"] in delivered_criteria else UNSPECIFIED_DELIVERY))
    if value["workflow"] == "fix" and value["acceptance"]["mode"] == "reproduced-bug":
        baseline_path = value["acceptance"].get("before_evidence", {}).get(repo)
        if any(c["id"] in value["acceptance"]["criterion_ids"] for c in criteria_for(value, repo)):
            require(baseline_path, "Reproduced bug needs recorded before failure")
            record = guarded_load(absolute_file(baseline_path, value), value)
            baseline = manifest(value, repo, record["after_manifest"])
            require(initial is not None, "Missing initial source for before failure")
            state.match(baseline, initial)
            require(record.get("scenario") == value["acceptance"]["original_scenario"],
                    "Before check exercised a different scenario")
            scenario_ids = set(value["acceptance"]["criterion_ids"]) & {c["id"] for c in criteria_for(value, repo)}
            for identifier in scenario_ids:
                sealed += proof(value, repo, baseline_path, baseline, identifier, expected_status="failed")
    return sealed


def history(directory, value=None):
    return history_service().history(directory, value)


def prior_lifecycle_event(events):
    return history_service().prior_lifecycle_event(events)


def capture_policy(contract_path, repo):
    """Use only the sealed initialized source scope and exclusions for later captures."""
    events = history(Path(contract_path).resolve().parent / repo)
    if not events:
        return [], []
    initial = events[0][2]
    require(initial.get("status") == "initialized", "Missing initialized source state")
    return initial.get("source_scope", []), initial.get("excludes", [])


def continuity_service():
    access = budget_continuity_rules.ContinuityAccess(
        guarded_load=guarded_load,
        guarded_sha=guarded_sha,
        history=history,
        audit_slice_history=audit_slice_history,
        pending_repo_recovery=pending_repo_recovery,
        validate_history=validate_history,
        timestamp=timestamp,
        lineage_factory=GateFixLineage)
    return budget_continuity_rules.BudgetContinuity(state, _artifact_access, access, REVIEW_FIX_BUDGET)


def continuity_history_seals(item):
    return continuity_service().continuity_history_seals(item)


def lineage_access():
    """Bind history operations for one lineage audit, including recursive validation."""
    return gate_lineage.LineageAccess(read_policy=read_policy, guard_path=guard_path, guarded_resolve=guarded_resolve,
                                      guarded_load=guarded_load, with_read_policy=with_read_policy,
                                      pending_repo_recovery=pending_repo_recovery, history=history,
                                      validate_history=validate_history, require=require,
                                      digest=state.digest, snapshot=GateFixLineage.snapshot)


class GateFixLineage(gate_lineage.GateFixLineage):
    def __init__(self, value, repo, cache=None, *, allow_invalid_telemetry=False):
        super().__init__(value, repo, cache, access=lineage_access(), limit=GATE_FIX_LIMIT,
                         allow_invalid_telemetry=allow_invalid_telemetry)

    @staticmethod
    def snapshot(path, repo, value):
        return (guarded_sha(guard_path(path, value), value), [(event_path.name, guarded_sha(event_path, value))
                                              for _, event_path, _ in history(path.parent / repo, value)])


def check_gate_sources_current(cache):
    for (path, repo, _), (_, _, snapshot, value) in cache.items():
        require(GateFixLineage.snapshot(path, repo, value) == snapshot, "Gate-fix source changed during audit")
        verified = {}
        check_seals(value.get("_audited_seals", {}), value, verified=verified)
        source = Path(value.get("_audited_contract_path", path))
        events = history(source.parent / repo, value)
        require(not pending_repo_recovery(source, value, repo, events),
                "Historical repo has an unsettled partial repair reservation")
        for index, (_, _, event) in enumerate(events):
            recovery_path = event.get("slice_repair_recovery_path")
            if recovery_path:
                references, seals = slice_repair_recovery(
                    source, value, repo, events[:index], recovery_path, event["source_manifest"],
                    event_manifest(value, repo, event), historical_seals=event.get("artifact_hashes", {}),
                    verified=verified)
                require(event.get("slice_gate_path") == references["slice_gate"]
                        and event.get("applied_path") == references["applied"]
                        and set(seals) <= event.get("artifact_hashes", {}).keys(),
                        "Historical slice repair recovery proof changed")
        if events and events[-1][2].get("scope_amendment_path"):
            latest = events[-1][2]
            scope_amendment(source, value, repo, latest["scope_amendment_path"], events,
                            manifest(value, repo, latest["initial_manifest"]))


def check_gate_budget_event(events, index, contract_seal, lineage, expect_budget):
    sequence, path, event = events[index]
    require(guarded_resolve(path, lineage.value).parent == guarded_resolve(path.parent, lineage.value),
            "Gate-fix state is outside its repo history")
    previous = events[index - 1][2] if index else {}
    repair = (event["status"] == "edited-unverified" and event.get("action") == "gate-fix"
              and not event.get("fix_requirement_amendment_applied"))
    if repair:
        require(index > 0, "Gate fix needs a preceding lifecycle state")
        gate_failure_proof(lineage.value, lineage.repo, event.get("gate_failure_path"), previous,
                           historical_seals=event.get("artifact_hashes", {}))
    current = event.get("gate_fix_count", 0)
    require(type(current) is int and current == previous.get("gate_fix_count", 0) + int(repair),
            "Historical gate-fix counter is not derived from repair events")
    require(current <= GATE_FIX_LIMIT, "Historical local gate-fix budget exceeded")
    budget = lineage.summary(current)
    if expect_budget or "gate_fix_budget" in event or "gate_fix_sources_sha256" in event:
        require(state.digest(event.get("gate_fix_budget")) == state.digest(budget)
                and event.get("gate_fix_sources_sha256") == lineage.source_hash(),
                "Historical gate-fix budget disagrees with audited history")
        require(not repair or budget["cumulative_used_attempts"] <= GATE_FIX_LIMIT,
                "Historical cumulative gate-fix budget exceeded")
        if index:
            previous_path = str(events[index - 1][1])
            require(event.get("artifact_hashes", {}).get(previous_path) == guarded_sha(previous_path, lineage.value),
                    "Missing or changed gate-fix predecessor seal")
    contract_path, contract_hash = contract_seal
    require(event.get("sequence") == sequence
            and event.get("artifact_hashes", {}).get(contract_path) == contract_hash,
            "Gate-fix history does not bind its sequence and contract")
    return budget


def historical_budget_sources(sources, repo, workflow, current_contract=None, visited_contracts=None,
                              gate_lineage=None, *, value=None):
    """Revalidate prior-run counters cited to carry budget usage into this run."""
    require(isinstance(sources, list) and sources, "Historical budget needs source runs")
    seen, validated, total = set(), [], 0
    for source in sources:
        require(isinstance(source, dict), "Invalid historical budget source")
        contract_path = absolute_file(source.get("contract_path"), value)
        resolved = guarded_resolve(contract_path, value)
        require(current_contract is None or resolved != guarded_resolve(Path(current_contract).absolute(), value),
                "Historical budget cannot reference its current run")
        require(resolved not in (visited_contracts or ()),
                "Historical budget reference cycle/current-run ancestry detected")
        require(resolved not in seen, "Duplicate historical budget contract")
        seen.add(resolved)
        require(guarded_sha(contract_path, value) == source.get("contract_sha256"),
                "Historical budget contract hash mismatch")
        historical_contract = guarded_load(contract_path, value)
        require(contract_path.parent.name == historical_contract.get("run_id"),
                "Historical budget contract/run directory mismatch")
        require(historical_contract.get("workflow") == workflow
                and repo in historical_contract.get("repos", []),
                "Historical budget workflow/repo mismatch")
        inherited = read_policy(value)
        historical_contract = with_read_policy(historical_contract, inherited)
        guard_path(contract_path, historical_contract)
        state_path = absolute_file(source.get("state_path"), historical_contract)
        directory = guard_path(contract_path.parent / repo, historical_contract)
        require(guarded_resolve(state_path.parent, historical_contract) == guarded_resolve(directory, historical_contract),
                "Historical budget state is outside its repo history")
        prior_events = history(directory, historical_contract)
        require(not pending_repo_recovery(contract_path, historical_contract, repo, prior_events),
                "Historical repo has an unsettled partial repair reservation")
        require(prior_events and guarded_resolve(state_path, historical_contract)
                == guarded_resolve(prior_events[-1][1], historical_contract)
                and guarded_sha(state_path, historical_contract) == source.get("state_sha256"),
                "Historical budget state hash/path mismatch")
        audited = (gate_lineage.audit(contract_path, visited_contracts or set()) if gate_lineage is not None
                   else validate_history(contract_path, repo, visited_contracts, inherited_policy=inherited))
        require(guarded_resolve(state_path, historical_contract)
                == guarded_resolve(Path(audited["state_path"]).absolute(), historical_contract)
                and audited["state_sha256"] == source.get("state_sha256")
                and guarded_sha(state_path, historical_contract) == source.get("state_sha256"),
                "Historical budget state hash/path mismatch")
        require(audited["run_id"] == source.get("run_id")
                and audited["review_fix_count"] == source.get("used_passes")
                and audited["review_fix_limit"] == source.get("effective_limit"),
                "Historical budget usage differs from audited run")
        used = audited["review_fix_count"]
        require(type(used) is int and used >= 0, "Invalid historical review-fix usage")
        total += used
        validated.append({"run_id": audited["run_id"], "contract_path": str(contract_path),
                          "contract_sha256": guarded_sha(contract_path, historical_contract), "state_path": str(state_path),
                          "state_sha256": guarded_sha(state_path, historical_contract), "used_passes": used,
                          "effective_limit": audited["review_fix_limit"]})
    return total, validated


def historical_budget_used(grants):
    """Carry non-shrinking historical usage through later grants."""
    return max((item.get("historical_used_passes", 0) for item in grants), default=0)


def audit_slice_history(contract_path, repo, slice_id, *, inherited_policy=(), visited_contracts=(), strict=False,
                        cache=None):
    access = slice_history.SliceHistoryAccess(
        absolute_file=absolute_file,
        audit_review_deferral=audit_review_deferral,
        bound=bound,
        budget_continuity=budget_continuity,
        check_event_seals=check_event_seals,
        check_seals=check_seals,
        guard_path=guard_path,
        guarded_history=guarded_history,
        guarded_load=guarded_load,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        read_policy=read_policy,
        recorded_binding_recheck=recorded_binding_recheck,
        replacement_chain=replacement_chain,
        require=require,
        reserve_predecessors=reserve_predecessors,
        timestamp=timestamp,
        with_read_policy=with_read_policy)
    return slice_history.audit_slice_history(contract_path, repo, slice_id, inherited_policy=inherited_policy,
                                             visited_contracts=visited_contracts, strict=strict, cache=cache,
                                             access=access, state=state, slicer=slicer, version=VERSION,
                                             transitions=SLICE_TRANSITIONS, review_limit=SLICE_REVIEW_FIX_BUDGET)


def budget_continuity(value, repo, contract_path, slice_id=None, *, visited_contracts=(), gate_lineage=None,
                      slice_cache=None):
    return continuity_service().budget_continuity(value, repo, contract_path, slice_id,
                                                   visited_contracts=visited_contracts, gate_lineage=gate_lineage,
                                                   slice_cache=slice_cache)


def history_seal(source, key):
    return continuity_service().history_seal(source, key)


def recovery_continuity(value, repo, item, slice_id, visited, gate_lineage):
    return continuity_service().recovery_continuity(value, repo, item, slice_id, visited, gate_lineage)


def related_run_service():
    access = related_runs.RelatedRunAccess(
        history=history,
        audit_slice_history=audit_slice_history,
        budget_continuity=budget_continuity,
        checked_slice_schedule=checked_slice_schedule,
        history_seal=history_seal,
        guarded_entries=guarded_entries,
        guarded_history=guarded_history,
        guarded_load=guarded_load,
        guarded_names=guarded_names,
        guarded_sha=guarded_sha,
        replacement_chain=replacement_chain,
        reserve_predecessors=reserve_predecessors,
        validate_history=validate_history,
        review_budget=review_budget,
        lineage_factory=GateFixLineage)
    return related_runs.RelatedRunAudit(state, _artifact_access, access)


def check_related_budgets(value, repo, contract_path, *, excluded_related_runs=(), related_inputs=None,
                          lineage_cache=None):
    return related_run_service().check_related_budgets(value, repo, contract_path,
        excluded_related_runs=excluded_related_runs, related_inputs=related_inputs, lineage_cache=lineage_cache)


def check_replacement_slice_coverage(value, repo, contract_path, related_paths, carried, *, lineage_cache=None):
    return related_run_service().check_replacement_slice_coverage(
        value, repo, contract_path, related_paths, carried, lineage_cache=lineage_cache)


def collect_setup_replacements(value, contract_path, repo, *, lineage=None, lineage_cache=None):
    return related_run_service().collect_setup_replacements(value, contract_path, repo, lineage=lineage,
                                                             lineage_cache=lineage_cache)


def all_setup_replacements(value, contract_path, *, lineage_cache=None):
    return related_run_service().all_setup_replacements(value, contract_path, lineage_cache=lineage_cache)


def review_budget(events, contract_path=None, value=None, repo=None, visited_contracts=None, *,
                  gate_lineage=None, certificate=None):
    access = review_budget_rules.ReviewBudgetAccess(
        absolute_file=absolute_file,
        bound=bound,
        budget_continuity=budget_continuity,
        check_gate_budget_event=check_gate_budget_event,
        continuity_history_seals=continuity_history_seals,
        fix_amendment_records=fix_amendment_records,
        guarded_load=guarded_load,
        guarded_resolve=guarded_resolve,
        historical_budget_sources=historical_budget_sources,
        prior_lifecycle_event=prior_lifecycle_event,
        read_policy=read_policy,
        require=require,
        sha=lambda path: guarded_sha(path, value),
        timestamp=timestamp,
        with_read_policy=with_read_policy)
    return review_budget_rules.review_budget(events, contract_path, value, repo, visited_contracts,
                                              gate_lineage=gate_lineage, certificate=certificate, access=access,
                                              state=state, version=VERSION, standard_limit=REVIEW_FIX_BUDGET)


def apply_budget_grant(contract_path, value, repo, request, events, previous, data, recovery_path=None, *,
                       gate_lineage=None):
    """Validate a user's one-time run-local grant and return its sealed summary."""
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


def repair_phase(contract_path, value, repo, request, events, expected_current_agent=None):
    """Validate recorded repair boundaries, not dispatch order or successful proof."""
    identifier = request.get("repair_phase_id")
    require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", identifier)
            and identifier not in {".", ".."}, "Repair needs current request repair_phase_id")
    for included in value["repos"]:
        for _, _, event in history(Path(contract_path).parent / included, value):
            require(not (event.get("status") == "edited-unverified"
                         and event.get("repair_phase_id") == identifier), "Repair phase already used")
    previous_path, previous = events[-1][1:]
    implementations = [(path, event) for _, path, event in events if event.get("status") == "implemented"]
    require(implementations, "Repair needs original implementation state")
    original_path, original = implementations[0]
    agent = original.get("original_agent_id")
    state.text(agent, "original implementer agent ID")
    require(previous.get("original_agent_id") == agent, "Repair original implementer identity changed")
    # Without rotation the current author is the original; a capsule handoff moves the repair to a new author.
    current = expected_current_agent or previous.get("current_author_agent_id") or agent
    handoff = request.get("capsule_handoff")
    # The start is recorded before the spawn, so it names the predecessor and the capsule; only the end
    # names the new author. Without a handoff both events name the current author.
    start_agent = current
    end_agent = handoff["new_agent_id"] if handoff else current
    if "slice_id" in request:
        # Sliced runs: the fix goes to the author of that slice, whose identity was recorded on implementation.
        start_agent = end_agent = (original.get("slice_authors") or {}).get(request["slice_id"])
        state.text(start_agent, "slice author agent ID")
    directory = Path(contract_path).parent / "telemetry"
    paths = [directory / f"{identifier}-{suffix}.json" for suffix in ("start", "end")]
    start, end = [guarded_load(absolute_file(p, value), value) for p in paths]
    action = request["action"]
    expected = {"schema_version": VERSION, "run_id": value["run_id"], "workflow": value["workflow"],
                "repo": repo, "phase_id": identifier, "action": action,
                "phase": "gate-fix" if action == "gate-fix" else "review-fix",
                "previous_state_path": str(previous_path), "previous_state_sha256": guarded_sha(previous_path, value)}
    if handoff:
        expected["capsule_path"] = str(absolute_file(handoff["capsule_path"], value))
    counter = "attempt" if action == "gate-fix" else "round"
    expected[counter] = (previous.get("gate_fix_count", 0) + 1 if counter == "attempt"
                         else previous.get("latest_review_round", 0))
    for record, event, agent_id in ((start, "phase-start", start_agent), (end, "phase-end", end_agent)):
        binding = {**expected, "agent_id": agent_id}
        require(isinstance(record, dict) and all(record.get(k) == v for k, v in binding.items())
                and record.get("event") == event, "Repair phase binding mismatch")
    require(end.get("start_sha256") == guarded_sha(paths[0], value), "Repair phase start hash mismatch")
    require(timestamp(previous["at"]) <= timestamp(start.get("at")) <= timestamp(end.get("at"))
            <= datetime.now(timezone.utc), "Repair phase timestamp is stale, future or reversed")
    require(end.get("status") in {"passed", "failed", "blocked", "interrupted"},
            "Repair phase is not closed with an actual result status")
    prior_boundaries = start.get("prior_repair_boundaries", {})
    require(isinstance(prior_boundaries, dict), "Invalid prior repair boundary bindings")
    for path, expected_hash in prior_boundaries.items():
        boundary = absolute_file(path, value)
        require(boundary.parent == directory and guarded_sha(boundary, value) == expected_hash,
                "Prior repair boundary changed")
    return [str(p) for p in paths] + [str(previous_path), str(original_path), *prior_boundaries]


def capsule_handoff(contract_path, value, repo, request, previous, events, current, fingerprint, slice_id=None):
    """Validate a fresh-author handoff from a run-local capsule; returns (sealed paths, new author)."""
    handoff = request["capsule_handoff"]
    require(value.get("author_rotation") == "capsule", "Capsule handoff needs author_rotation: capsule")
    require(isinstance(handoff, dict) and set(handoff) == {"capsule_path", "new_agent_id"},
            "Capsule handoff needs capsule_path and new_agent_id")
    state.text(handoff["new_agent_id"], "new author agent ID")
    require(handoff["new_agent_id"] != current, "Handoff must change the author")
    paths = check_repair_capsule(contract_path, value, repo, handoff["capsule_path"], events, current, fingerprint, slice_id)
    return paths, handoff["new_agent_id"]


def check_repair_capsule(contract_path, value, repo, path, events, current, fingerprint, slice_id=None, *,
                         require_local_manifest=False):
    capsule_file = (run_local_evidence_path(path, Path(contract_path).parent, value, "Repair capsule")
                    if require_local_manifest else absolute_file(path, value))
    require(guarded_resolve(capsule_file, value).is_relative_to(guarded_resolve(Path(contract_path).parent, value)),
            "Capsule must be run-local")
    capsule = guarded_load(capsule_file, value)
    bound(value, repo, capsule)
    require(capsule.get("written_by") == current, "Capsule must be written by the current author")
    require(capsule.get("source_fingerprint") == fingerprint, "Capsule is stale for the recorded source")
    if slice_id is not None:
        require(capsule.get("slice_id") == slice_id, "Capsule belongs to another slice")
    require(not any(event.get("capsule_handoff", {}).get("capsule_path") == str(capsule_file)
                    for _, _, event in events), "Capsule already consumed by a handoff")
    for _, _, event in events:
        if not event.get("repo_repair_recovery_path"):
            continue
        recovery = guarded_load(absolute_file(event["repo_repair_recovery_path"], value), value)
        phase_id = recovery.get("phase_id")
        require(isinstance(phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id)
                and phase_id not in {".", ".."}, "Invalid recovered repair phase")
        start = guarded_load(Path(contract_path).parent / "telemetry" / f"{phase_id}-start.json", value)
        used = start.get("capsule_path")
        require(not used or guarded_resolve(used, value) != guarded_resolve(capsule_file, value),
                "Capsule already consumed by a partial repair handoff")
        if recovery.get("kind") == "ship-repo-partial-retry-continuation-v1":
            for artifact in recovery.get("artifact_hashes", {}):
                artifact_path = Path(artifact)
                if (guarded_resolve(artifact_path.parent, value)
                        != guarded_resolve(Path(contract_path).parent / "telemetry", value)
                        or not artifact_path.name.endswith("-start.json")):
                    continue
                boundary = guarded_load(artifact_path, value)
                used = boundary.get("capsule_path")
                require(not used or guarded_resolve(used, value) != guarded_resolve(capsule_file, value),
                        "Capsule already consumed by a partial repair handoff")
    if require_local_manifest:
        used_paths = (event.get("capsule_handoff", {}).get("capsule_path") for _, _, event in events)
        require(not any(isinstance(used, str) and guarded_resolve(Path(used).absolute(), value)
                        == guarded_resolve(capsule_file, value)
                        for used in used_paths), "Capsule already consumed by a handoff")
    manifest_file = (run_local_evidence_path(capsule["manifest_path"], Path(contract_path).parent, value,
                                             "Repair capsule manifest") if require_local_manifest
                     else absolute_file(capsule["manifest_path"], value))
    require(state.checked_manifest(manifest_file, loader=lambda path: guarded_load(path, value))["fingerprint"] == fingerprint,
            "Capsule manifest differs from the recorded source")
    return [str(capsule_file), str(manifest_file)]


def phase_binding_recovery(contract_path, value, repo, request, events, final):
    """Recover one malformed fresh-author phase pair without editing immutable telemetry."""
    path = absolute_file(request.get("phase_binding_recovery_path"), value)
    root = guarded_resolve(Path(contract_path).parent, value)
    require(guarded_resolve(path, value).is_relative_to(root), "Phase-binding recovery must be run-local")
    recovery = guarded_load(path, value)
    bound(value, repo, recovery)
    require(recovery.get("kind") == "ship-phase-binding-recovery-v1"
            and recovery.get("reason") == "fresh-author handoff capsule_path was omitted from immutable phase events"
            and isinstance(recovery.get("user_authorization"), str) and recovery["user_authorization"].strip(),
            "Invalid phase-binding recovery declaration")
    require(len(events) >= 3 and events[-1][2].get("status") == "blocked"
            and prior_lifecycle_event(events)[2].get("status") == "needs-fix", "Recovery requires blocked state after needs-fix")
    blocked_path, blocked = events[-1][1], events[-1][2]
    previous_path, previous = prior_lifecycle_event(events)[1:]
    require(recovery.get("blocked_state_path") == str(blocked_path)
            and recovery.get("blocked_state_sha256") == guarded_sha(blocked_path, value)
            and recovery.get("preceding_state_path") == str(previous_path)
            and recovery.get("preceding_state_sha256") == guarded_sha(previous_path, value),
            "Recovery state binding mismatch")
    identifier = recovery.get("phase_id")
    require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", identifier)
            and identifier not in {".", ".."} and recovery.get("capsule_path"),
            "Recovery must name the recorded repair phase and capsule")
    start_path = root / "telemetry" / f"{identifier}-start.json"
    end_path = root / "telemetry" / f"{identifier}-end.json"
    start, end = (guarded_load(absolute_file(path, value), value) for path in (start_path, end_path))
    action = "review-fix"
    expected = {"schema_version": VERSION, "run_id": value["run_id"], "workflow": value["workflow"],
                "repo": repo, "phase_id": identifier, "action": action, "phase": "review-fix",
                "previous_state_path": str(previous_path), "previous_state_sha256": guarded_sha(previous_path, value),
                "round": previous.get("latest_review_round", 0)}
    for record, event, agent in ((start, "phase-start", previous.get("current_author_agent_id")),
                                 (end, "phase-end", recovery.get("new_author_agent_id"))):
        require(isinstance(record, dict) and record.get("event") == event and record.get("agent_id") == agent
                and all(record.get(key) == val for key, val in expected.items()),
                "Recovery phase records differ from immutable observed boundaries")
    require(end.get("status") == "passed" and end.get("start_sha256") == guarded_sha(start_path, value),
            "Recovery requires a completed phase with matching start hash")
    require(timestamp(previous["at"]) <= timestamp(start["at"]) <= timestamp(end["at"])
            <= datetime.now(timezone.utc), "Recovery phase timestamps invalid")
    handoff = {"capsule_path": recovery["capsule_path"], "new_agent_id": recovery["new_author_agent_id"]}
    current = previous.get("current_author_agent_id") or previous.get("original_agent_id")
    capsule_paths, author = capsule_handoff(contract_path, value, repo, {"capsule_handoff": handoff},
                                            previous, events[:-1], current, previous["source_fingerprint"])
    require(author == end.get("agent_id") and final["fingerprint"] == blocked["source_fingerprint"],
            "Recovery source differs from the blocked repair source")
    require(blocked.get("review_path") == previous.get("review_path")
            and blocked.get("review_fingerprint") == previous.get("review_fingerprint"),
            "Blocked state changed review context")
    result_capsule_path = absolute_file(recovery.get("result_capsule_path"), value)
    result_capsule = guarded_load(result_capsule_path, value)
    bound(value, repo, result_capsule)
    require(result_capsule.get("written_by") == author
            and result_capsule.get("source_fingerprint") == final["fingerprint"],
            "Recovery result capsule does not bind the completed repair source")
    result_manifest = absolute_file(result_capsule.get("manifest_path"), value)
    require(state.checked_manifest(result_manifest, loader=lambda path: guarded_load(path, value))["fingerprint"]
            == final["fingerprint"],
            "Recovery result capsule manifest differs from repaired source")
    return [str(path), str(start_path), str(end_path), str(blocked_path), str(previous_path),
            *capsule_paths, str(result_capsule_path), str(result_manifest)], handoff


def author_identity_recovery(contract_path, value, repo, request, events, final):
    """Recover author identity from a sealed earlier capsule when lifecycle metadata lagged it."""
    path = absolute_file(request.get("author_identity_recovery_path"), value)
    root = guarded_resolve(Path(contract_path).parent, value)
    require(guarded_resolve(path, value).is_relative_to(root), "Author-identity recovery must be run-local")
    recovery = guarded_load(path, value)
    bound(value, repo, recovery)
    require(recovery.get("kind") == "ship-author-identity-recovery-v1"
            and recovery.get("reason") == "prior capsule recovery did not advance current_author_agent_id"
            and isinstance(recovery.get("user_authorization"), str) and recovery["user_authorization"].strip(),
            "Invalid author-identity recovery declaration")
    require(events and events[-1][2].get("status") == "needs-fix", "Identity recovery requires needs-fix state")
    latest_path, latest = events[-1][1], events[-1][2]
    anchor_path = absolute_file(recovery.get("handoff_state_path"), value)
    require(guarded_resolve(anchor_path, value).is_relative_to(root), "Identity recovery anchor must be run-local")
    require(recovery.get("handoff_state_sha256") == guarded_sha(anchor_path, value), "Identity recovery anchor hash mismatch")
    anchor_matches = [(state_path, event) for _, state_path, event in events if state_path == anchor_path]
    require(len(anchor_matches) == 1 and anchor_matches[0][1].get("status") == "edited-unverified",
            "Identity recovery handoff state is not in history")
    anchor = anchor_matches[0][1]
    require(recovery.get("latest_state_path") == str(latest_path)
            and recovery.get("latest_state_sha256") == guarded_sha(latest_path, value), "Identity recovery latest state mismatch")
    capsule_handoff = anchor.get("capsule_handoff")
    require(isinstance(capsule_handoff, dict), "Identity recovery anchor has no capsule handoff")
    capsule_path = absolute_file(capsule_handoff.get("capsule_path"), value)
    require(str(capsule_path) == recovery.get("capsule_path"), "Identity recovery capsule mismatch")
    capsule = guarded_load(capsule_path, value)
    bound(value, repo, capsule)
    manifest_path = absolute_file(capsule.get("manifest_path"), value)
    require(capsule.get("written_by") == anchor.get("original_agent_id")
            and state.checked_manifest(manifest_path, loader=lambda path: guarded_load(path, value))["fingerprint"]
            == capsule.get("source_fingerprint"),
            "Identity recovery capsule does not prove its author/source binding")
    handoff_phase_id = recovery.get("handoff_phase_id")
    require(isinstance(handoff_phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", handoff_phase_id)
            and handoff_phase_id not in {".", ".."}, "Invalid identity recovery handoff phase ID")
    handoff_records = [guarded_load(root / "telemetry" / f"{handoff_phase_id}-{suffix}.json", value)
                       for suffix in ("start", "end")]
    handoff_previous_path = absolute_file(handoff_records[0].get("previous_state_path"), value)
    handoff_previous = next((event for _, event_path, event in events if event_path == handoff_previous_path), None)
    require(handoff_records[0].get("event") == "phase-start" and handoff_records[1].get("event") == "phase-end"
            and handoff_records[0].get("agent_id") == capsule.get("written_by")
            and handoff_records[1].get("agent_id") == capsule_handoff.get("new_agent_id")
            and handoff_previous is not None and handoff_previous.get("status") == "needs-fix"
            and capsule.get("source_fingerprint") == handoff_previous.get("source_fingerprint")
            and handoff_records[0].get("previous_state_sha256") == guarded_sha(handoff_previous_path, value)
            and handoff_records[1].get("previous_state_path") == str(handoff_previous_path)
            and handoff_records[1].get("previous_state_sha256") == guarded_sha(handoff_previous_path, value)
            and handoff_records[1].get("start_sha256") == guarded_sha(root / "telemetry" / f"{handoff_phase_id}-start.json", value)
            and handoff_records[1].get("status") == "passed", "Identity recovery handoff phase is invalid")
    author_capsule_path = absolute_file(recovery.get("author_capsule_path"), value)
    author_capsule = guarded_load(author_capsule_path, value)
    bound(value, repo, author_capsule)
    author_manifest = absolute_file(author_capsule.get("manifest_path"), value)
    require(author_capsule.get("written_by") == capsule_handoff.get("new_agent_id")
            and author_capsule.get("source_fingerprint") == anchor.get("source_fingerprint")
            and state.checked_manifest(author_manifest, loader=lambda path: guarded_load(path, value))["fingerprint"]
            == anchor.get("source_fingerprint"),
            "Identity recovery author capsule is invalid")
    result_capsule_path = absolute_file(recovery.get("result_capsule_path"), value)
    result_capsule = guarded_load(result_capsule_path, value)
    bound(value, repo, result_capsule)
    result_manifest = absolute_file(result_capsule.get("manifest_path"), value)
    require(result_capsule.get("written_by") == author_capsule.get("written_by")
            and result_capsule.get("source_fingerprint") == final["fingerprint"]
            and state.checked_manifest(result_manifest, loader=lambda path: guarded_load(path, value))["fingerprint"]
            == final["fingerprint"],
            "Identity recovery result capsule does not bind the repaired source")
    phase_id = recovery.get("phase_id")
    require(isinstance(phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id)
            and phase_id not in {".", ".."}, "Invalid identity recovery phase ID")
    phase_records = [guarded_load(root / "telemetry" / f"{phase_id}-{suffix}.json", value)
                     for suffix in ("start", "end")]
    require(all(record.get("phase_id") == phase_id and record.get("agent_id") == author_capsule.get("written_by")
                and record.get("previous_state_path") == str(latest_path)
                and record.get("previous_state_sha256") == guarded_sha(latest_path, value)
                and record.get("action") == "review-fix" and record.get("round") == latest.get("latest_review_round")
                for record in phase_records), "Identity recovery does not match the current repair phase")
    require(phase_records[0].get("event") == "phase-start" and phase_records[1].get("event") == "phase-end"
            and phase_records[1].get("start_sha256") == guarded_sha(root / "telemetry" / f"{phase_id}-start.json", value)
            and phase_records[1].get("status") == "passed", "Identity recovery repair phase is not complete")
    require(request.get("repair_phase_id") == phase_id,
            "Identity recovery must be tied to the edited-unverified repair phase")
    require(recovery.get("current_author_agent_id") == author_capsule.get("written_by")
            and recovery.get("current_author_agent_id") != latest.get("current_author_agent_id"),
            "Identity recovery author does not differ from stale metadata")
    return str(path), recovery["current_author_agent_id"], [str(path), str(anchor_path), str(capsule_path),
                                                             str(manifest_path),
                                                             str(root / "telemetry" / f"{handoff_phase_id}-start.json"),
                                                             str(root / "telemetry" / f"{handoff_phase_id}-end.json"),
                                                             str(author_capsule_path), str(author_manifest), str(result_capsule_path),
                                                             str(result_manifest), *(str(root / "telemetry" / name)
                                                             for name in guarded_names(root / "telemetry", value)
                                                             if name.startswith(phase_id) and name.endswith(".json"))]


def review_decision_access():
    return review_decisions.ReviewDecisionAccess(
        absolute_file=absolute_file,
        bound=bound,
        guarded_load=guarded_load,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        manifest=manifest,
        prior_lifecycle_event=prior_lifecycle_event,
        require=require,
        run_local_evidence_path=run_local_evidence_path,
        spec=spec,
        state=state,
        timestamp=timestamp,
        validate_review_deferral=validate_review_deferral,
    )


def validate_review_deferral(contract_path, value, repo, events, path, final, slice_id=None, *, event_time=None):
    return review_decisions.validate_review_deferral(contract_path, value, repo, events, path, final, slice_id,
                                                      event_time=event_time, access=review_decision_access())


def audit_review_deferral(contract_path, value, repo, events, index, slice_id=None):
    return review_decisions.audit_review_deferral(contract_path, value, repo, events, index, slice_id,
                                                  access=review_decision_access())


def deferral_history(events, value):
    return review_decisions.deferral_history(events, value, access=review_decision_access())


def accept_review_findings(contract_path, value, repo, events, request, final, slice_id=None):
    return review_decisions.accept_review_findings(contract_path, value, repo, events, request, final, slice_id,
                                                   access=review_decision_access())


def transition(contract_path, repo, request_path, out):
    return repo_transition_module.transition(contract_path, repo, request_path, out, access=repo_transition_access())


def require_run_local(value, root, paths):
    """A certificate must not seal mutable documents (stage status/handoff notes edited after completion)."""
    run_dir = guarded_resolve(Path(root).absolute(), value)
    repo_roots = [guarded_resolve(Path(p).absolute(), value) for p in value["repo_paths"].values()]
    for path in paths:
        resolved = guarded_resolve(Path(path).absolute(), value)
        require(resolved.is_relative_to(run_dir) or any(resolved.is_relative_to(r) for r in repo_roots),
                f"Certificate seals a document outside the run directory: {path}; "
                "seal a run-local immutable snapshot instead")


def slice_matrix(value, repo, item, path, final):
    record = guarded_load(absolute_file(path, value), value)
    bound(value, repo, record)
    entries = record.get("rows")
    require(isinstance(entries, list), "Missing slice matrix rows")
    wanted = {(c["criterion_id"], c["part"]) for c in item["contributions"]}
    seen = {(e.get("criterion_id"), e.get("part")) for e in entries}
    require(len(seen) == len(entries) and wanted <= seen, "Slice matrix must cover every slice contribution once")
    sealed = [path]
    for entry in entries:
        require(entry.get("status") in {"verified", "unverified"}, "Invalid slice matrix status")
        for field in ("assertion", "reason"):
            state.text(entry.get(field), "slice matrix " + field)
        require(isinstance(entry.get("evidence_paths"), list), "Missing slice matrix evidence list")
        if entry["status"] == "verified":
            require(entry["evidence_paths"], "Verified slice row lacks proof")
        for evidence_path in entry["evidence_paths"]:
            evidence_status = guarded_load(absolute_file(evidence_path, value), value).get("status")
            if entry["status"] == "verified":
                evidence_status = "passed"
            require(evidence_status in {"passed", "failed", "unverified"}, "Invalid evidence status")
            sealed += proof(value, repo, evidence_path, final, entry["criterion_id"], expected_status=evidence_status)
    return sealed


def integration_resume(value, repo, run, authorization, start, events, slice_id):
    return slice_coordination.integration_resume(value, repo, run, authorization, start, events, slice_id, access=slice_coordination_access())


def integration_checkpoint(value, repo, contract_path, plan, items, slice_id, previous, events, request, final, sibling_histories=None, *, verified=None):
    return slice_coordination.integration_checkpoint(value, repo, contract_path, plan, items, slice_id, previous, events, request, final, sibling_histories, verified=verified, access=slice_coordination_access())


def predecessor_provenance(value, repo, contract_path, items, slice_id, final, request):
    return slice_coordination.predecessor_provenance(value, repo, contract_path, items, slice_id, final, request, access=slice_coordination_access())


def slice_transition(contract_path, repo, slice_id, schedule_path, request_path, out):
    return slice_transition_module.slice_transition(contract_path, repo, slice_id, schedule_path, request_path, out, access=slice_transition_access())


def check_accepted_delivery(value, repo, item, event):
    delivery, paths = deliverable_binding(value, repo, event.get("deliverable_manifest_path"), slice_item=item)
    paths += recheck_pre_review(value, repo, event, event_manifest(value, repo, event), delivery)
    seals = event.get("artifact_hashes", {})
    require(all(seals.get(path) == guarded_sha(absolute_file(path, value), value) for path in paths),
            "Slice acceptance is missing a current artifact seal")
    if delivery is not None:
        match_delivery_reference(guarded_load(absolute_file(event["review_path"], value), value), delivery)
    return paths


def check_slice_delivery(value, repo, gate_path, manifest_path=None):
    declaration = value.get("slice_schedules", {}).get(repo)
    if declaration is None or not has_bound_pre_review(value, repo):
        return []
    schedule, plan = checked_slice_schedule(value, repo, declaration["path"])
    gate_path = run_local_path(value, gate_path, file=True)
    gate = guarded_load(gate_path, value)
    bound(value, repo, gate)
    require(gate.get("schedule_sha256") == plan["schedule_sha256"], "Slice gate has the wrong schedule")
    require(set(gate.get("slices", {})) == {item["id"] for item in schedule["slices"]}, "Slice gate omits slices")
    rows = {} if manifest_path is None else {
        row["id"]: row for row in guarded_load(run_local_path(value, manifest_path, file=True), value)["deliverables"]}
    sealed = [str(gate_path)]
    for item in schedule["slices"]:
        identifier = item["id"]
        events = history(Path(value["_contract_path"]).parent / repo / "slices" / identifier, value)
        require(events and events[-1][2]["status"] == "accepted", f"Slice not accepted: {identifier}")
        _, path, event = events[-1]
        require(gate["slices"][identifier] == guarded_sha(path, value) == gate["artifact_hashes"].get(str(path)),
                f"Slice {identifier} changed after slice-gate; run slice-gate again")
        require(event.get("schedule_sha256") == plan["schedule_sha256"] and event.get("slice_id") == identifier,
                "Slice state has the wrong schedule or scope")
        sealed += [str(path), *check_accepted_delivery(value, repo, item, event)]
        for dep, expected in event["dependency_states"].items():
            require(gate["slices"].get(dep) == expected, f"Slice {identifier} has a stale predecessor")
        if rows and event.get("deliverable_manifest_path"):
            recorded = guarded_load(run_local_path(value, event["deliverable_manifest_path"], file=True), value)
            for row in recorded["deliverables"]:
                require(row["id"] in rows and {k: v for k, v in row.items() if k != "snapshot"}
                        == {k: v for k, v in rows[row["id"]].items() if k != "snapshot"},
                        f"Repo deliverable differs from accepted slice {identifier}: {row['id']}")
    return sealed


def delivery_status(value, repo, event, *, slice_item=None, recheck=True):
    entries = value.get("deliverables", {}).get(repo, [])
    if not entries:
        return []
    current = event or {}
    path = current.get("deliverable_manifest_path")
    selected, _ = deliverable_selection(value, repo, slice_item)
    due = {entry["id"] for entry in selected}
    result = {entry["id"]: {"id": entry["id"], "path": entry["path"],
                            "required_at": delivery_scope(entry), "status": "pending"} for entry in entries}
    if not path:
        return list(result.values())
    try:
        path = str(run_local_path(value, path, file=True))
        reference = {"path": path, "sha256": guarded_sha(path, value)}
        require(current.get("artifact_hashes", {}).get(path) == reference["sha256"], "Deliverable manifest seal changed")
        _, rows = read_deliverable_manifest(value, repo, path, slice_item=slice_item)
    except (ValueError, OSError, TypeError, KeyError) as error:
        for identifier in due:
            result[identifier].update(status="stale", error=str(error))
        return list(result.values())
    for entry, version in rows:
        row = result[entry["id"]]
        row.update(status="verified", manifest=reference,
                   version={key: val for key, val in version.items() if key != "id"})
        if recheck:
            try:
                validate_deliverable_row(value, entry, version)
            except (ValueError, OSError, TypeError, KeyError) as error:
                row.update(status="stale", error=str(error))
    return list(result.values())


def check_input_status(value, repo, event):
    result = []
    paths = [*event.get("pre_review_evidence_paths", []), *event.get("gate_evidence_paths", [])]
    if event.get("assessment_path"):
        report = guarded_load(absolute_file(event["assessment_path"], value), value)
        paths.extend(path for row in report["criteria"] for path in row["evidence_paths"])
    for path in dict.fromkeys(paths):
        record = guarded_load(absolute_file(path, value), value)
        binding = record.get("input_bindings")
        if not binding:
            continue
        manifest_path = checked_reference(value, binding["before"])
        observation = guarded_load(manifest_path, value)
        item = {"check_id": observation["check_id"], "evidence_path": path, "bindings": binding,
                "inputs": observation["inputs"], "status": "verified"}
        try:
            require(event.get("artifact_hashes", {}).get(path) == guarded_sha(path, value), "Check evidence seal changed")
            validate_input_binding(value, repo, record)
        except (ValueError, OSError) as error:
            item.update(status="stale", error=str(error))
        result.append(item)
    return result


def confirm_completion_versions(value, summaries):
    """Check paths again after building the seal map for every repo."""
    guard = excluded_guard(value)
    for repo in summaries.values():
        deliveries = [item["version"] for item in repo.get("deliverables", []) if "store" in item["version"]]
        checks = [*repo.get("check_inputs", []),
                  *(row for rows in repo.get("slice_check_inputs", {}).values() for row in rows)]
        inputs = [row for check in checks for row in check["inputs"]]
        for row in deliveries + inputs:
            path, name = row["path"], row["store"]
            actual = store.observe(path, store_file(value, path, name), guard, hash_contents=False)
            expected = {key: row[key] for key in actual}
            expected["directories"] = [entry[:2] for entry in expected["directories"]]
            require(actual == expected, f"STORE path changed during completion: {path}")


def accepted_slices(contract_path, repo, ids):
    value = contract(contract_path)
    root = guarded_resolve(value["repo_paths"][repo], value)
    tables = state.policy_tables(read_policy(value), pinned=True)
    memo = {}
    items = {}
    if ids and has_bound_pre_review(value, repo) and repo in value.get("slice_schedules", {}):
        schedule, _ = checked_slice_schedule(value, repo, value["slice_schedules"][repo]["path"])
        items = {item["id"]: item for item in schedule["slices"]}

    def current(identifier, visiting):
        if identifier in memo:
            return memo[identifier]
        if identifier in visiting:
            return False
        directory = Path(contract_path).parent / repo / "slices" / identifier
        events = history(directory, value)
        if not events or events[-1][2]["status"] != "accepted":
            return False
        event = events[-1][2]
        valid = all(state.file_state(state.safe_path(
                        root, name, guard=lambda path: state.check_path_exclusions(path, tables)), pinned=True) == recorded
                    for name, recorded in event["accepted_files"].items())
        if valid and identifier in items:
            try:
                check_accepted_delivery(value, repo, items[identifier], event)
            except (ValueError, OSError):
                valid = False
        for dep, expected in event["dependency_states"].items():
            dep_events = history(Path(contract_path).parent / repo / "slices" / dep, value)
            valid = (valid and bool(dep_events) and guarded_sha(dep_events[-1][1], value) == expected
                     and current(dep, visiting | {identifier}))
        memo[identifier] = valid
        return valid

    return {identifier for identifier in ids if current(identifier, set())}


def slice_gate(contract_path, repo, schedule_path, initial_path, source_path, out, amendment_path=None):
    return slice_coordination.slice_gate(contract_path, repo, schedule_path, initial_path, source_path, out, amendment_path, access=slice_coordination_access())


def prepare_slice_gate(contract_path, repo, schedule_path, initial_path, source_path, amendment_path=None):
    return slice_coordination.prepare_slice_gate(contract_path, repo, schedule_path, initial_path, source_path, amendment_path, access=slice_coordination_access())


def recovery_reference(run, reference, label, value):
    require(isinstance(reference, dict) and set(reference) == {"path", "sha256"},
            f"Slice repair recovery needs a path and hash for {label}")
    path = absolute_file(reference["path"], value)
    require(guarded_resolve(path, value).is_relative_to(guarded_resolve(Path(run).absolute(), value)),
            f"Slice repair recovery {label} must be run-local")
    require(guarded_sha(path, value) == reference["sha256"], f"Slice repair recovery {label} hash mismatch")
    return str(path)


def gate_slice_histories(value, repo, gate, histories, *, verified=None):
    """Select the accepted history prefixes sealed by a gate, even after later slice operations."""
    require(set(gate.get("slices", {})) == set(histories), "Slice gate does not bind the approved schedule")
    prefixes = {}
    for identifier, events in histories.items():
        expected = gate["slices"][identifier]
        matches = [i for i, path, _ in events if gate["artifact_hashes"].get(str(path)) == expected]
        require(len(matches) == 1, f"Slice gate needs a sealed accepted state for {identifier}")
        prefix = events[:matches[0]]
        _, path, accepted = prefix[-1]
        require(guarded_sha(path, value) == expected and accepted.get("status") == "accepted",
                f"Slice gate does not bind an accepted state for {identifier}")
        inherited = {}
        for _, _, event in prefix:
            bound(value, repo, event)
            require(event.get("slice_id") == identifier and event.get("schedule_sha256") == gate["schedule_sha256"],
                    f"Foreign slice history for {identifier}")
            check_event_seals(value, repo, event, inherited, verified=verified)
            inherited = event["artifact_hashes"]
        prefixes[identifier] = prefix
    return prefixes


def slice_repair_recovery(contract_path, value, repo, events, recovery_path, source_path, final, historical_seals=None, *, verified=None):
    return slice_coordination.slice_repair_recovery(contract_path, value, repo, events, recovery_path, source_path, final, historical_seals, verified=verified, access=slice_coordination_access())


def batches(contract_path, repo, value=None):
    return slice_scheduling.batches(contract_path, repo, value, access=slice_scheduling_access())


def batch_start(contract_path, repo, schedule_path, members, base_path, baseline_dir, scope, out):
    return slice_scheduling.batch_start(contract_path, repo, schedule_path, members, base_path, baseline_dir, scope, out, access=slice_scheduling_access())


def batch_barrier(contract_path, repo, schedule_path, start_path, manifest_path, results_path, out):
    return slice_scheduling.batch_barrier(contract_path, repo, schedule_path, start_path, manifest_path, results_path, out, access=slice_scheduling_access())


SLICE_FIELDS = ("id", "title", "contributions", "write_scope", "depends_on", "interfaces", "targeted_checks",
                "resources", "parallel_allowed")


def scope_prefix(pattern):
    return scope.scope_prefix(pattern, state.relative_path)


def scopes_overlap(left, right):
    return scope.scopes_overlap(left, right, state.relative_path)


def predecessor_review_audit(value, repo, source, lineage_cache):
    return slice_scheduling.predecessor_review_audit(value, repo, source, lineage_cache, access=slice_scheduling_access())


def require_carried_repo_owners(schedule, changed, historical_scope, carried, names):
    return slice_scheduling.require_carried_repo_owners(schedule, changed, historical_scope, carried, names, access=slice_scheduling_access())


def carried_repo_scope(value, repo, schedule, *, lineage_cache=None):
    return slice_scheduling.carried_repo_scope(value, repo, schedule, lineage_cache=lineage_cache, access=slice_scheduling_access())


def slice_schedule(contract_path, repo, schedule_path):
    return slice_scheduling.slice_schedule(contract_path, repo, schedule_path, access=slice_scheduling_access())


def selected_slice(value, repo, slice_id=None, schedule_path=None):
    return slice_scheduling.selected_slice(value, repo, slice_id, schedule_path, access=slice_scheduling_access())


def checked_slice_schedule(value, repo, schedule_path, *, lineage_cache=None):
    return slice_scheduling.checked_slice_schedule(value, repo, schedule_path, lineage_cache=lineage_cache, access=slice_scheduling_access())


def gate_budget_certificate(contract_path, value, repo, events, *, lineage_cache=None):
    return repo_history.gate_budget_certificate(
        contract_path, value, repo, events, lineage_cache=lineage_cache, guard_path=guard_path,
        guarded_load=guarded_load, guarded_sha=guarded_sha, all_setup_replacements=all_setup_replacements,
        require=require, version=VERSION)


def validate_history(contract_path, repo, visited_contracts=None, read_excludes=(), *, inherited_policy=(), lineage_cache=None, lineage_out=None, verified_out=None, _candidate=None, _snapshot=None):
    return history_audit.validate_history(contract_path, repo, visited_contracts, read_excludes, inherited_policy=inherited_policy, lineage_cache=lineage_cache, lineage_out=lineage_out, verified_out=verified_out, _candidate=_candidate, _snapshot=_snapshot, access=history_audit_access())


def pending_slice_recovery(events):
    if events and events[-1][2]["status"] in {"edited-unverified", "pre-review-passed"}:
        for _, _, event in reversed(events):
            if event["status"] in {"implemented", "edited-unverified"}:
                return event if event.get("slice_repair_recovery_path") else None
    return None


def recovery_reservation_access():
    return recovery_reservation.RecoveryReservationAccess(
        guarded_load=guarded_load,
        guarded_names=guarded_names,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        require=require,
        run_local_evidence_path=run_local_evidence_path,
        guarded_exists=guarded_exists)


def pending_repo_recovery(contract_path, value, repo, events, *, ignore_invalid=False):
    return recovery_reservation.pending_repo_recovery(contract_path, value, repo, events,
                                                       ignore_invalid=ignore_invalid,
                                                       access=recovery_reservation_access())


def repo_recovery_reservation_status(contract_path, value, reservation):
    return recovery_reservation.repo_recovery_reservation_status(contract_path, value, reservation,
                                                                  access=recovery_reservation_access())


def review_budget_status(contract_path, repo, slice_id=None):
    """Read-only pre-dispatch budget check bound to the repo's latest immutable state."""
    contract_file = absolute_file(contract_path)
    value = contract(contract_file)
    require(repo in value["repos"], "Unknown review-budget repo")
    check_related_budgets(value, repo, contract_file)
    directory = contract_file.parent / repo
    if slice_id is not None:
        schedules = value.get("slice_schedules", {})
        require(repo in schedules, "Repository has no slice schedule")
        plan = slice_schedule(contract_file, repo, schedules[repo]["path"])
        require(any(slice_id in group for group in plan["groups"]), "Unknown slice")
        directory = directory / "slices" / slice_id
    events = history(directory, value)
    require(events, "No lifecycle history")
    inherited = {}
    for _, path, event in events:
        bound(value, repo, event)
        if slice_id is not None:
            require(event.get("slice_id") == slice_id and event.get("schedule_sha256") == plan["schedule_sha256"],
                    "Slice history belongs to a different slice or schedule")
        check_event_seals(value, repo, event, inherited)
        inherited = event.get("artifact_hashes", {})
    lineage = GateFixLineage(value, repo) if slice_id is None else None
    limit, grants = (review_budget(events, contract_file, value, repo, gate_lineage=lineage) if slice_id is None
                     else (events[-1][2].get("review_fix_limit", SLICE_REVIEW_FIX_BUDGET), []))
    latest_path, latest = events[-1][1:]
    scope = (sorted(set(latest.get("scope", [])) | set(latest.get("source_scope", [])))
             if slice_id is None else latest.get("touched", []))
    current = state.capture(value["repo_paths"][repo], scope, latest.get("excludes", []),
                            repo_read_excludes(value, repo), policies=read_policy(value))
    recorded = manifest(value, repo, latest["source_manifest"])
    changed = sorted(source_names(value, repo).changed(recorded, current, missing=state.MISSING))
    source_matches = not changed and recorded["head"] == current["head"]
    context = latest
    if latest.get("status") == "capped" and len(events) >= 2:
        context = prior_lifecycle_event(events)[2]
    elif (latest.get("status") == "blocked" and len(events) >= 2
          and events[-2][2].get("status") == "needs-fix"
          and latest.get("review_path") == events[-2][2].get("review_path")):
        context = events[-2][2]
    findings = []
    review_path = context.get("review_path")
    recovery = pending_slice_recovery(events) if slice_id is None else None
    if review_path and (context.get("status") == "needs-fix" or recovery):
        findings = guarded_load(absolute_file(review_path, value), value)["findings"]
    active_ids = set(context.get("deferred_finding_ids", []))
    actionable = [item for item in findings if item["id"] not in active_ids]
    used = latest.get("review_fix_count", 0)
    historical_used = historical_budget_used(grants)
    result = {"run_id": value["run_id"], "repo": repo, "state_path": str(latest_path),
            "state_sha256": guarded_sha(latest_path, value), "latest_status": latest["status"],
            "limit": limit, "used_passes": used, "remaining_passes": max(0, limit - used),
            "exhausted": used >= limit, "open_finding_ids": sorted(item["id"] for item in findings),
            "open_findings": findings,
            "repair_finding_ids": sorted(item["id"] for item in actionable),
            "deferred_finding_ids": sorted(active_ids),
            "findings_by_severity": {severity: sum(item.get("severity") == severity for item in findings)
                                     for severity in ("Critical", "Warning", "Suggestion")},
            "source_matches_state": source_matches, "changed_source_paths": changed,
            "grants": grants, "status": "valid"}
    if slice_id is None:
        reservation = pending_repo_recovery(contract_file, value, repo, events)
        if reservation:
            result.update(repo_recovery_reservation_status(contract_file, value, reservation))
            result["remaining_passes"] = max(0, result["remaining_passes"] - 1)
            result["exhausted"] = result["remaining_passes"] == 0
    if slice_id is not None:
        result["slice_id"] = slice_id
    elif latest["status"] == "needs-fix" and not source_matches and repo in value.get("slice_schedules", {}):
        result["next_step"] = (
            "HEAD changed since the repo review. Reconcile HEAD before recovery."
            if recorded["head"] != current["head"] else
            "For authorized and reaccepted slice repairs, run slice-gate and submit slice_repair_recovery_path "
            "via transition. Follow the repo review fix recovery procedure in PROTOCOL.md."
            + (" A user-approved budget grant bound to the recovery is required." if used >= limit else ""))
    if lineage is not None:
        result["gate_fix_budget"] = lineage.summary(latest.get("gate_fix_count", 0))
    continuity = budget_continuity(value, repo, contract_file, slice_id)
    if continuity:
        result.update({"historical_used_passes": continuity["used_passes"],
                       "historical_effective_limit": continuity["effective_limit"],
                       "cumulative_used_passes": continuity["used_passes"] + used,
                       "continuity": continuity})
    if historical_used:
        result.update({"historical_used_passes": historical_used,
                       "cumulative_used_passes": historical_used + used})
    return result


def repo_partial_recovery(contract_path, value, repo, events, phase_id, retry_id, capsule_path=None, *, historical=False):
    return repo_recovery.repo_partial_recovery(contract_path, value, repo, events, phase_id, retry_id, capsule_path, historical=historical, access=repo_recovery_access())


def recovery_dependency_access():
    return recovery_dependencies.RecoveryDependencyAccess(
        bound=bound,
        event_manifest=event_manifest,
        fix_amendment_records=fix_amendment_records,
        fresh=fresh,
        guarded_exists=guarded_exists,
        guarded_load=guarded_load,
        guarded_names=guarded_names,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        history=history,
        read_policy=read_policy,
        repo_read_excludes=repo_read_excludes,
        require=require,
        run_local_evidence_path=run_local_evidence_path,
        spec=spec,
        state=state,
        timestamp=timestamp,
        validate_history=validate_history)


def validate_retry_predecessor_dependencies(contract_path, value, repo, predecessor, snapshots, *, through=None):
    return recovery_dependencies.validate_retry_predecessor_dependencies(
        contract_path, value, repo, predecessor, snapshots, through=through, access=recovery_dependency_access())


def validate_retry_dependencies(contract_path, value, repo, previous, finding_ids, snapshots, at, *, historical):
    return recovery_dependencies.validate_retry_dependencies(
        contract_path, value, repo, previous, finding_ids, snapshots, at, historical=historical,
        access=recovery_dependency_access())


def inspect_failed_repo_retry(contract_path, value, repo, events, start_path, *, visited=None):
    return repo_recovery.inspect_failed_repo_retry(contract_path, value, repo, events, start_path, visited=visited, access=repo_recovery_access())


def repo_retry_continuation_declaration(contract_path, value, repo, events, inspected, retry_id, capsule_path):
    return repo_recovery.repo_retry_continuation_declaration(contract_path, value, repo, events, inspected, retry_id, capsule_path, access=repo_recovery_access())


def prepare_repo_retry_continuation(contract_path, value, repo, events, failed_phase_id, retry_id, capsule_path=None):
    return repo_recovery.prepare_repo_retry_continuation(contract_path, value, repo, events, failed_phase_id, retry_id, capsule_path, access=repo_recovery_access())


def repo_retry_dependency_snapshots(contract_path, value, repo, finding_ids, *, require_current=True):
    return recovery_dependencies.repo_retry_dependency_snapshots(
        contract_path, value, repo, finding_ids, require_current=require_current, access=recovery_dependency_access())


def require_no_retry_dependency_writers(contract_path, value, repo, snapshots, start_at, end_at):
    return recovery_dependencies.require_no_retry_dependency_writers(
        contract_path, value, repo, snapshots, start_at, end_at, access=recovery_dependency_access())


def repo_retry_evidence_context(contract_path, value, repo, retry_id, finding_id):
    return repo_recovery_evidence.repo_retry_evidence_context(contract_path, value, repo, retry_id, finding_id, access=repo_recovery_evidence_access())


def repo_retry_observation_paths(value, repo, evidence, finding_id, retry_start_path, *, historical=False):
    return repo_recovery_evidence.repo_retry_observation_paths(value, repo, evidence, finding_id, retry_start_path, historical=historical, access=repo_recovery_evidence_access())


def validate_repo_finding_freshness(value, applied, start_path, settled_at, *, historical=False):
    return repo_recovery_evidence.validate_repo_finding_freshness(value, applied, start_path, settled_at, historical=historical, access=repo_recovery_evidence_access())


def validate_repo_partial_retry(contract_path, value, repo, events, recovery_path, retry_id, final, applied_path, *, historical=False, settled_at=None):
    return repo_recovery_evidence.validate_repo_partial_retry(contract_path, value, repo, events, recovery_path, retry_id, final, applied_path, historical=historical, settled_at=settled_at, access=repo_recovery_evidence_access())


def review_fix_next(contract_path, repo, capsule_path=None, blocked_phase_id=None, retry_phase_id=None, *, failed_retry_phase_id=None):
    return repo_recovery.review_fix_next(contract_path, repo, capsule_path, blocked_phase_id, retry_phase_id, failed_retry_phase_id=failed_retry_phase_id, access=repo_recovery_access())


def complete(contract_path, out):
    access = completion.CompletionAccess(
        REVIEW_FIX_BUDGET=REVIEW_FIX_BUDGET,
        VERSION=VERSION,
        absolute_file=absolute_file,
        all_setup_replacements=all_setup_replacements,
        assessment=assessment,
        budget_continuity=budget_continuity,
        check_event_seals=check_event_seals,
        check_gate_sources_current=check_gate_sources_current,
        check_input_status=check_input_status,
        check_related_budgets=check_related_budgets,
        check_set=check_set,
        check_slice_delivery=check_slice_delivery,
        confirm_completion_versions=confirm_completion_versions,
        contract=contract,
        deferral_history=deferral_history,
        deliverable_binding=deliverable_binding,
        delivery_status=delivery_status,
        fresh=fresh,
        guarded_entries=guarded_entries,
        guarded_history=guarded_history,
        guarded_load=guarded_load,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        has_bound_pre_review=has_bound_pre_review,
        historical_budget_used=historical_budget_used,
        history=history,
        manifest=manifest,
        match_delivery_reference=match_delivery_reference,
        history_snapshot=history_snapshot,
        recheck_pre_review=recheck_pre_review,
        require=require,
        require_run_local=require_run_local,
        require_unreserved=require_unreserved,
        scope_amendment=scope_amendment,
        seal_files=seal_files,
        state=state,
        validate_history=validate_history,
    )
    return completion.complete(contract_path, out, access=access)


def slice_only_review_base(value, repo, contract_path, scope, baseline_dir, *, startup=None, slice_id=None):
    """Bind a review base to audited slices that predate repository lifecycle state."""
    declaration = value["original_review_base"]
    entries = [item for item in value.get("budget_continuity", [])
               if item.get("repo") == repo and item.get("slice_id") is not None]
    require(entries, "Slice-only review base needs predecessor slices")
    if len(entries) > 1:
        require("inherited_read_policy" in value,
                "Slice-only review with multiple sources needs a complete inherited read policy")
    names = source_names(value, repo)
    combined_policy = read_policy(value)
    supplied = {(root, path) for root, paths in combined_policy for path in paths}
    first_events, direct_states, direct_heads, slice_bases, seals = [], {}, {}, {}, []
    for item in entries:
        effective = with_read_policy(value, combined_policy)
        budget_continuity(effective, repo, contract_path, item["slice_id"])
        current = item
        visited = set()
        direct = True
        inherited = combined_policy
        later_base = None
        while current:
            source_policy = {"_read_policy": inherited}
            source = absolute_file(current.get("source_contract_path"), source_policy)
            source_id = state.relative_path(current.get("source_slice_id"))
            key = (guarded_resolve(source, source_policy), source_id)
            require(key not in visited, "Slice-only review base history cycle")
            visited.add(key)
            predecessor = with_read_policy(guarded_load(source, source_policy), inherited)
            if "inherited_read_policy" in value:
                required = {(root, path) for root, paths in declared_read_policy(predecessor) for path in paths}
                require(required <= supplied, "Inherited read policy omits a predecessor exclusion")
            inherited = read_policy(predecessor)
            combined_policy = read_policy(with_read_policy(value, (*combined_policy, *inherited)))
            predecessor = with_read_policy(predecessor, combined_policy)
            inherited = read_policy(predecessor)
            names = source_names(with_read_policy(value, combined_policy), repo)
            require(not guarded_history(source.parent / repo, predecessor),
                    "Slice-only review base requires a predecessor without repo state")
            audit = audit_slice_history(source, repo, source_id, inherited_policy=inherited, strict=True)
            expected_history = current.get("source_history_sha256")
            require(audit["state_sha256"] == current.get("source_state_sha256")
                    and (audit["history_sha256"] == expected_history or (not direct and expected_history is None)),
                    f"Slice-only history changed: {source_id}")
            events = guarded_history(source.parent / repo / "slices" / source_id, predecessor)
            first, latest = events[0][2], events[-1][2]
            schedule_ref = predecessor.get("slice_schedules", {}).get(repo)
            require(isinstance(schedule_ref, dict), f"Slice-only predecessor lacks a schedule: {source_id}")
            schedule_path = absolute_file(schedule_ref.get("path"), predecessor)
            require(guarded_sha(schedule_path, predecessor) == schedule_ref.get("sha256"),
                    f"Slice-only predecessor schedule changed: {source_id}")
            schedule = guarded_load(schedule_path, predecessor)
            require(isinstance(schedule, dict) and schedule.get("schema_version") == VERSION
                    and schedule.get("approved") is True
                    and schedule.get("run_id") == predecessor.get("run_id") and schedule.get("repo") == repo,
                    f"Slice-only predecessor schedule is not approved: {source_id}")
            state.text(schedule.get("approved_by"), "slice-only predecessor schedule approver")
            timestamp(schedule.get("approved_at"))
            items = [entry for entry in schedule.get("slices", []) if entry.get("id") == source_id]
            require(len(items) == 1 and isinstance(items[0].get("write_scope"), list),
                    f"Slice-only predecessor has no unique scope: {source_id}")
            previous_touched = set()
            for _, _, event in events:
                event_paths = event.get("touched")
                require(isinstance(event_paths, list) and all(isinstance(path, str) for path in event_paths),
                        f"Slice-only predecessor has invalid touched paths: {source_id}")
                event_touched = names.keys(event_paths)
                require(event.get("schedule_sha256") == schedule_ref["sha256"]
                        and event.get("base_manifest") == first.get("base_manifest")
                        and previous_touched <= event_touched
                        and all(in_scope(path, items[0]["write_scope"], names) for path in event_paths),
                        f"Slice-only predecessor scope or base changed: {source_id}")
                previous_touched = event_touched
            first_events.append((timestamp(first["at"]), source, first, predecessor))
            current_manifest = event_manifest(predecessor, repo, latest)
            first_base = manifest(predecessor, repo, first["base_manifest"])
            require(current_manifest["head"] == first_base["head"],
                    f"Slice-only predecessor HEAD changed during work: {source_id}")
            for _, _, event in events:
                for field in ("base_manifest", "source_manifest"):
                    artifact = absolute_file(event.get(field), predecessor)
                    require(event.get("artifact_hashes", {}).get(str(artifact)) == guarded_sha(artifact, predecessor),
                            f"Slice-only {field} lacks a valid history seal: {source_id}")
                require(manifest(predecessor, repo, event["base_manifest"])["head"] == first_base["head"]
                        and event_manifest(predecessor, repo, event)["head"] == first_base["head"],
                        f"Slice-only predecessor HEAD changed during work: {source_id}")
            current_files = names.files(current_manifest["files"])
            touched = names.keys(latest.get("touched", []))
            require(touched <= current_files.keys(), f"Slice-only source lacks touched files: {source_id}")
            if later_base is not None:
                later_files = names.files(later_base["files"])
                require(later_base["head"] == current_manifest["head"],
                        f"Slice-only predecessor HEAD differs at handoff: {source_id}")
                require(all(path in later_files and later_files[path] == current_files[path] for path in touched),
                        f"Slice-only predecessor source differs at handoff: {source_id}")
            anchor = next((event for _, _, event in reversed(events)
                           if event.get("status") in {"implemented", "edited-unverified"}), None)
            require(anchor is not None, f"Slice-only history lacks an implementation anchor: {source_id}")
            anchor_files = names.files(event_manifest(predecessor, repo, anchor)["files"])
            require(all(current_files[path] == anchor_files.get(path, state.MISSING) for path in touched),
                    f"Slice-only predecessor has unrecorded changes: {source_id}")
            if direct:
                direct_states[item["slice_id"]] = {path: current_files[path] for path in touched}
                direct_heads[item["slice_id"]] = current_manifest["head"]
                direct = False
            else:
                require(touched <= direct_states[item["slice_id"]].keys(),
                        f"Slice-only successor omits predecessor paths: {source_id}")
            seals.extend((str(source), audit["state_path"], str(schedule_path), first["base_manifest"],
                          latest["source_manifest"]))
            prior = [entry for entry in predecessor.get("budget_continuity", [])
                     if entry.get("repo") == repo and entry.get("slice_id") == source_id]
            require(len(prior) <= 1, "Duplicate slice-only predecessor continuity")
            later_base = first_base
            if not prior:
                slice_bases[item["slice_id"]] = later_base
            current = prior[0] if prior else None
    value = with_read_policy(value, combined_policy)
    names = source_names(value, repo)
    direct_states = {identifier: names.files(files) for identifier, files in direct_states.items()}
    _, first_source, first, first_value = min(first_events, key=lambda entry: entry[0])
    first_value = with_read_policy(first_value, combined_policy)
    initial_path = absolute_file(first.get("base_manifest"), first_value)
    require(guarded_resolve(initial_path, first_value) == guarded_resolve(declaration.get("initial_manifest"), value),
            "Slice-only review base differs from earliest slice base")
    initial = manifest(first_value, repo, initial_path)
    initial_files = names.files(initial["files"])
    expected = {}
    owners = {}
    for identifier, paths in direct_states.items():
        require(slice_bases[identifier]["head"] == initial["head"],
                f"Slice-only bases use different HEAD revisions: {identifier}")
        require(direct_heads[identifier] == initial["head"],
                f"Slice-only predecessor HEAD changed: {identifier}")
        slice_files = names.files(slice_bases[identifier]["files"])
        for path, file_state in paths.items():
            require(path not in owners, f"Slice-only path has multiple owners: {path}")
            require(path in initial_files, f"Slice-only base lacks path: {path}")
            require(path in slice_files and slice_files[path] == initial_files[path],
                    f"Slice-only bases disagree for path: {path}")
            owners[path] = identifier
            expected[path] = file_state
    changed = {path for path, file_state in expected.items() if initial_files[path] != file_state}
    if scope is not None:
        scope_keys = names.keys(scope)
        required = changed if slice_id is None else {path for path in changed if owners[path] == slice_id}
        require(required <= scope_keys, "Review omits predecessor changes: " + ", ".join(sorted(required - scope_keys)))
        require(scope_keys <= initial_files.keys(), "Slice-only base lacks full review scope")
    else:
        scope_keys = changed
    baseline = guarded_resolve(baseline_dir, value)
    require(baseline == guarded_resolve(declaration.get("first_touch_baseline"), value)
            and baseline.is_relative_to(guarded_resolve(first_source.parent, first_value)),
            "Slice-only baseline must belong to the earliest predecessor")
    for path in sorted(scope_keys):
        record = state.baseline_record(Path(value["repo_paths"][repo]), baseline, path,
                                       guard=lambda name: guard_path(name, value))
        require(record is not None and record.get("state") == initial_files[path]
                and state.file_state(state.safe_path(baseline, record["path"],
                                                    guard=lambda name: guard_path(name, value))) == record["state"],
                f"Slice-only first-touch record differs: {path}")
    if startup is not None:
        require(startup["head"] == initial["head"], "Successor startup HEAD differs from slice history")
        actual = names.files(startup["files"])
        for path in scope_keys:
            require(actual.get(path, state.MISSING) == expected.get(path, initial_files[path]),
                    f"Successor startup differs from slice history: {path}")
    return seals, owners, changed


def successor_review_base(value, repo, contract_path, scope, baseline_dir, *, startup=None, lineage_cache=None):
    """Bind a successor's review to the predecessor's audited first-touch base."""
    declaration = value.get("original_review_base")
    if declaration is None:
        return []
    require(isinstance(declaration, dict), "Invalid original review base")
    if declaration.get("repo") != repo:
        return []
    continuity = [item for item in value.get("budget_continuity", [])
                  if item.get("repo") == repo and item.get("slice_id") is None]
    if not continuity:
        seals, _, _ = slice_only_review_base(value, repo, contract_path, scope, baseline_dir, startup=startup)
        return seals
    require(len(continuity) == 1 and "recovery_sources" not in continuity[0],
            "Original review base needs one audited repository predecessor")
    item = continuity[0]
    source = absolute_file(item.get("source_contract_path"), value)
    audit = predecessor_review_audit(value, repo, source, lineage_cache)
    require(audit["state_sha256"] == item.get("source_state_sha256")
            and audit["history_sha256"] == item.get("source_history_sha256"),
            "Original review base predecessor history changed")
    predecessor = with_read_policy(guarded_load(source, value), read_policy(value))
    latest = guarded_load(audit["state_path"], predecessor)
    initial_path = absolute_file(latest.get("initial_manifest"), predecessor)
    declared_initial = absolute_file(declaration.get("initial_manifest"), value)
    require(guarded_resolve(declared_initial, value) == guarded_resolve(initial_path, predecessor),
            "Original review base initial manifest differs from predecessor")
    historical_baseline = guarded_resolve(latest.get("baseline_dir"), predecessor)
    require(guarded_resolve(declaration.get("first_touch_baseline"), value) == historical_baseline
            and guarded_resolve(baseline_dir, value) == historical_baseline,
            "Original review base baseline differs from predecessor")
    initial = manifest(predecessor, repo, initial_path)
    historical = event_manifest(predecessor, repo, latest)
    names = source_names(predecessor, repo)
    historical_scope = names.keys(latest.get("scope", []))
    historical_changes = names.changed(initial, historical)
    changed = historical_changes & historical_scope
    if startup is not None:
        require(scope is not None, "Successor startup requires a declared scope")
        scope_keys = names.keys(scope)
        unowned = (historical_changes - historical_scope) & scope_keys
        require(not unowned, "Successor scope claims unowned predecessor changes: " + ", ".join(sorted(unowned)))
        startup_files = names.files(startup["files"])
        historical_files = names.files(historical["files"])
        drift = {name for name in scope_keys
                 if startup_files.get(name, state.MISSING) != historical_files.get(name, state.MISSING)}
        require(not drift, "Successor startup differs from predecessor on scoped paths: " + ", ".join(sorted(drift)))
    events = history(source.parent / repo, predecessor)
    anchor = next((event for _, _, event in reversed(events)
                   if event.get("status") in {"implemented", "edited-unverified"}), None)
    require(anchor is not None or not changed, "Predecessor changes lack a recorded implementation")
    if anchor is not None:
        anchor_files = names.files(event_manifest(predecessor, repo, anchor)["files"])
        historical_files = names.files(historical["files"])
        for name in historical_scope:
            require(anchor_files.get(name, state.MISSING) == historical_files.get(name, state.MISSING),
                    f"Predecessor path has unrecorded changes after the last repair: {name}")
    if scope is not None:
        missing = changed - names.keys(scope)
        require(not missing, "Review omits predecessor changes: " + ", ".join(sorted(missing)))
    initial_files = names.files(initial["files"])
    for name in sorted(names.keys(scope) if scope is not None else changed):
        record = state.baseline_record(Path(predecessor["repo_paths"][repo]), historical_baseline, name,
                                       guard=lambda path: guard_path(path, predecessor))
        require(record is not None and record.get("state") == initial_files.get(name, state.MISSING)
                and state.file_state(state.safe_path(historical_baseline, record["path"],
                                                    guard=lambda path: guard_path(path, predecessor))) == record["state"],
                f"Original review base first-touch record differs: {name}")
    return [str(source), audit["state_path"], str(initial_path), latest["source_manifest"]]


def packet(contract_path, repo, scope_path, baseline_dir, out):
    value = contract(contract_path)
    require_unreserved(value, contract_path, repo)
    require(repo in value["repos"], "Unknown packet repo")
    scope = scope_input(Path(scope_path).absolute(), value)
    successor_review_base(value, repo, contract_path, scope, baseline_dir)
    directory = Path(out)
    require(directory.is_absolute() and guard_path(directory, value).resolve().is_relative_to(Path(contract_path).parent.resolve()),
            "Review packet must remain in run directory")
    require(not directory.exists(), "Review packet directory already exists")
    events = history(Path(contract_path).parent / repo, value)
    previous_state = events[-1][2] if events else {}
    source_scope = sorted(set(scope) | set(previous_state.get("source_scope", [])))
    excludes = previous_state.get("excludes", [])
    read_excludes = repo_read_excludes(value, repo)
    current = state.capture(value["repo_paths"][repo], source_scope, excludes, read_excludes,
                            policies=read_policy(value))
    changes = state.delta(value["repo_paths"][repo], baseline_dir, scope)
    state.match(current, state.capture(value["repo_paths"][repo], source_scope, excludes, read_excludes,
                                       policies=read_policy(value)))
    reviews = [e[2] for e in events if e[2]["status"] in {"needs-fix", "reviewed"}
               and not e[2].get("budget_grant_applied") and not e[2].get("deferral_applied")
               and not e[2].get("fix_requirement_amendment_applied")]
    previous = manifest(value, repo, reviews[-1]["source_manifest"]) if reviews else None
    changed = sorted(source_names(value, repo).changed(previous, current)
                     if previous else current["files"])
    open_findings = (guarded_load(absolute_file(reviews[-1]["review_path"], value), value)["findings"]
                     if reviews else [])
    state.write_once(directory / "source.json", current)
    state.write_once(directory / "delta.json", changes)
    index = {
        "schema_version": VERSION, "run_id": value["run_id"], "repo": repo,
        "source_manifest": str(directory / "source.json"), "delta_path": str(directory / "delta.json"),
        "scope": scope, "changed_since_review": changed, "criteria": criteria_for(value, repo),
        "required_passes": value["required_passes"][repo],
        "prior_reviews": [r["review_path"] for r in reviews],
        "open_findings": open_findings,
    }
    recovery = pending_slice_recovery(events)
    if recovery:
        index["slice_repair_recovery_path"] = recovery["slice_repair_recovery_path"]
        index["applied_path"] = recovery["applied_path"]
    if value.get("original_review_base", {}).get("repo") == repo:
        index["artifact_hashes"] = seal_files([contract_path, index["source_manifest"], index["delta_path"]], value)
    state.write_once(directory / "index.json", index)


def successor_review_packet(value, repo, contract_path, scope, baseline_dir, final, review_result):
    path = run_local_evidence_path(review_result.get("packet_path"), Path(contract_path).parent, value,
                                   "Successor review packet")
    require(guarded_sha(path, value) == review_result.get("packet_sha256"), "Successor review packet hash mismatch")
    index = guarded_load(path, value)
    bound(value, repo, index)
    require(index.get("scope") == scope, "Successor review packet scope differs from review")
    source_path = absolute_file(index.get("source_manifest"), value)
    delta_path = absolute_file(index.get("delta_path"), value)
    require(source_path.parent == path.parent and delta_path.parent == path.parent,
            "Successor review packet files must share its directory")
    expected = {str(contract_path), str(source_path), str(delta_path)}
    seals = index.get("artifact_hashes")
    require(isinstance(seals, dict) and expected <= seals.keys(), "Successor review packet lacks file seals")
    check_seals(seals, value)
    state.match_source(manifest(value, repo, source_path), final, repo_read_excludes(value, repo))
    require(guarded_load(delta_path, value) == state.delta(value["repo_paths"][repo], baseline_dir, scope),
            "Successor review packet delta differs from first-touch source")
    return [str(path), str(source_path), str(delta_path)]


def record_evidence(contract_path, repo, request_path, out):
    value = contract(contract_path)
    record = guarded_load(absolute_file(request_path, value), value)
    return record_evidence_record(contract_path, repo, record, out)


def prepare_evidence_record(contract_path, repo, record):
    access = evidence_record.EvidenceRecordAccess(
        VERSION=VERSION,
        absolute_file=absolute_file,
        amended_execution_binding=amended_execution_binding,
        amended_static_binding=amended_static_binding,
        bind_amended_dependencies=bind_amended_dependencies,
        bound=bound,
        contract=contract,
        execution_binding=execution_binding,
        guard_path=guard_path,
        guarded_load=guarded_load,
        guarded_sha=guarded_sha,
        history=history,
        manifest=manifest,
        pending_repo_recovery=pending_repo_recovery,
        repo_read_excludes=repo_read_excludes,
        repo_retry_observation_paths=repo_retry_observation_paths,
        require=require,
        require_unreserved=require_unreserved,
        requirement_amendment_suffix=requirement_amendment_suffix,
        seal_files=seal_files,
        state=state,
        unique_ids=unique_ids,
        validate_delivery_reference=validate_delivery_reference,
        validate_input_binding=validate_input_binding,
    )
    return evidence_record.prepare_evidence_record(contract_path, repo, record, access)


def record_evidence_record(contract_path, repo, record, out):
    return evidence_record.record_evidence_record(
        contract_path, repo, record, out, prepare_evidence_record=prepare_evidence_record, contract=contract,
        guarded_resolve=guarded_resolve, require=require, state=state)


def resolve_batch_record(entry, value=None):
    return evidence_record.resolve_batch_record(entry, value, require=require, guarded_load=guarded_load,
                                                absolute_file=absolute_file)


def record_evidence_batch(contract_path, records, stop_on_fail=False):
    return evidence_batch.record_evidence_batch(
        contract_path, records, stop_on_fail=stop_on_fail, state=state,
        require=require, contract=contract, guarded_resolve=guarded_resolve,
        guarded_exists=guarded_exists, resolve_batch_record=resolve_batch_record,
        prepare_evidence_record=prepare_evidence_record)


def phase(contract_path, request_path, out):
    value = contract(contract_path)
    record = guarded_load(absolute_file(request_path, value), value)
    return phase_from_record(contract_path, record, out)


def phase_from_flags(contract_path, out, *, phase_id, phase, event, repo=None, status=None,
                     end_reason=None, agent_id=None, round=None, attempt=None, session_id=None, at=None,
                     action=None, previous_state_path=None, previous_state_sha256=None,
                     checkpoint_path=None, capsule_path=None, slice_id=None, gate_results=None,
                     tool_use_id=None, repair_recovery_path=None, recovery_phase_id=None, finding_id=None):
    record = {"phase_id": phase_id, "phase": phase, "event": event, "repo": repo,
              "at": at or datetime.now(timezone.utc).isoformat()}
    for key, value in (("status", status), ("end_reason", end_reason), ("agent_id", agent_id),
                       ("round", round), ("attempt", attempt), ("session_id", session_id), ("action", action),
                       ("previous_state_path", previous_state_path),
                       ("previous_state_sha256", previous_state_sha256),
                       ("checkpoint_path", checkpoint_path), ("capsule_path", capsule_path), ("slice_id", slice_id),
                       ("tool_use_id", tool_use_id), ("repair_recovery_path", repair_recovery_path),
                       ("recovery_phase_id", recovery_phase_id), ("finding_id", finding_id)):
        if value is not None:
            record[key] = value
    if gate_results is not None:
        record["gate_results"] = gate_results
    return phase_from_record(contract_path, record, out)


def phase_from_record(contract_path, record, out):
    access = phase_events.PhaseAccess(
        bound=bound,
        check_related_budgets=check_related_budgets,
        checked_slice_schedule=checked_slice_schedule,
        contract=contract,
        event_manifest=event_manifest,
        fresh=fresh,
        history=history,
        pending_repo_recovery=pending_repo_recovery,
        repo_retry_dependency_snapshots=repo_retry_dependency_snapshots,
        repo_retry_evidence_context=repo_retry_evidence_context,
        require_unreserved=require_unreserved,
        review_fix_next=review_fix_next,
        seal_files=seal_files,
        slice_capture_paths=slice_capture_paths,
        timestamp=timestamp,
        validate_history=validate_history,
        guarded_load=guarded_load,
        guarded_names=guarded_names,
        guarded_sha=guarded_sha,
        guarded_exists=guarded_exists)
    recorder = phase_events.PhaseRecorder(state, _artifact_access, slicer, VERSION, END_REASONS, access)
    return recorder.phase_from_record(contract_path, record, out)


def digest_access():
    return digest_module.DigestAccess(
        GateFixLineage=GateFixLineage,
        REVIEW_FIX_BUDGET=REVIEW_FIX_BUDGET,
        TERMINAL=TERMINAL,
        TRANSITIONS=TRANSITIONS,
        absolute_file=absolute_file,
        artifact_reference=artifact_reference,
        assessment=assessment,
        bound=bound,
        budget_continuity=budget_continuity,
        check_event_seals=check_event_seals,
        check_input_status=check_input_status,
        check_set=check_set,
        checked_slice_schedule=checked_slice_schedule,
        collect_setup_replacements=collect_setup_replacements,
        contract=contract,
        criteria_for=criteria_for,
        delivery_status=delivery_status,
        digest=digest,
        guard_path=guard_path,
        guarded_exists=guarded_exists,
        guarded_load=guarded_load,
        guarded_names=guarded_names,
        guarded_resolve=guarded_resolve,
        has_bound_pre_review=has_bound_pre_review,
        historical_budget_used=historical_budget_used,
        history=history,
        manifest=manifest,
        matrix=matrix,
        pending_repo_recovery=pending_repo_recovery,
        prior_lifecycle_event=prior_lifecycle_event,
        read_policy=read_policy,
        replacement_chain=replacement_chain,
        repo_recovery_reservation_status=repo_recovery_reservation_status,
        require=require,
        review_budget=review_budget,
        scope_amendment=scope_amendment,
        staged_deliverables=staged_deliverables,
        state=state,
        timestamp=timestamp,
        with_read_policy=with_read_policy,
    )


def digest(contract_path, repo, verbose=False):
    return digest_module.digest(contract_path, repo, verbose, access=digest_access())


def digest_all_repos(contract_path, verbose=False):
    return digest_module.digest_all_repos(contract_path, verbose, access=digest_access())
