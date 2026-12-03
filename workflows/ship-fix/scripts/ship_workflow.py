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
review_budget_status_module = _load_internal("review_budget_status")
budget_continuity_rules = _load_internal("budget_continuity")
related_runs = _load_internal("related_runs")
lifecycle_rules = _load_internal("lifecycle_rules")
transition_inputs = _load_internal("transition_inputs")
repo_edits = _load_internal("repo_edits")
repair_module = _load_internal("repair")
review_packet_module = _load_internal("review_packet")
review_evaluation = _load_internal("review_evaluation")
budget_grants = _load_internal("budget_grants")
evidence_proofs = _load_internal("evidence_proofs")
matrix_validation = _load_internal("matrix_validation")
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
    return matrix_validation.matrix(value, repo, path, final, absolute_file=absolute_file, bound=bound, criteria_for=criteria_for, guarded_load=guarded_load, proof=proof, require=require, spec=spec, state=state)


def submission_evidence_errors(value, repo, path, final, key):
    return matrix_validation.submission_evidence_errors(value, repo, path, final, key, absolute_file=absolute_file, bound=bound, guarded_load=guarded_load, proof=proof, require=require, spec=spec)


def review_access():
    return review_evaluation.ReviewAccess(
        absolute_file=absolute_file,
        bound=bound,
        finding_proof=finding_proof,
        guarded_load=guarded_load,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        require=require,
        source_names=source_names,
        spec=spec,
        state=state,
        unique_ids=unique_ids,
    )


def assessment_access():
    return review_evaluation.AssessmentAccess(
        UNSPECIFIED_DELIVERY=UNSPECIFIED_DELIVERY,
        absolute_file=absolute_file,
        bound=bound,
        criteria_for=criteria_for,
        guarded_load=guarded_load,
        guarded_sha=guarded_sha,
        history=history,
        manifest=manifest,
        match_delivery_reference=match_delivery_reference,
        proof=proof,
        require=require,
        require_independent_checker=require_independent_checker,
        run_local_evidence_path=run_local_evidence_path,
        spec=spec,
        state=state,
    )


def apply_budget_grant_access():
    return budget_grants.BudgetGrantAccess(
        REVIEW_FIX_BUDGET=REVIEW_FIX_BUDGET,
        absolute_file=absolute_file,
        bound=bound,
        budget_continuity=budget_continuity,
        guarded_load=guarded_load,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        historical_budget_sources=historical_budget_sources,
        historical_budget_used=historical_budget_used,
        prior_lifecycle_event=prior_lifecycle_event,
        require=require,
        review_budget=review_budget,
        state=state,
        timestamp=timestamp,
    )


def review(value, repo, path, final, scope, prior_paths, run_root=None, evidence_seals=None):
    return review_evaluation.review(value, repo, path, final, scope, prior_paths, run_root, evidence_seals, access=review_access())


def assessment(value, repo, path, final, initial=None, *, delivery=None):
    return review_evaluation.assessment(value, repo, path, final, initial, delivery=delivery, access=assessment_access())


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
    return budget_grants.apply_budget_grant(contract_path, value, repo, request, events, previous, data, recovery_path, gate_lineage=gate_lineage, access=apply_budget_grant_access())


def repair_phase_access():
    return repair_module.RepairPhaseAccess(
        VERSION=VERSION,
        absolute_file=absolute_file,
        guarded_load=guarded_load,
        guarded_sha=guarded_sha,
        history=history,
        require=require,
        state=state,
        timestamp=timestamp,
    )


def capsule_handoff_access():
    return repair_module.CapsuleHandoffAccess(
        check_repair_capsule=check_repair_capsule,
        require=require,
        state=state,
    )


def check_repair_capsule_access():
    return repair_module.CheckRepairCapsuleAccess(
        absolute_file=absolute_file,
        bound=bound,
        guarded_load=guarded_load,
        guarded_resolve=guarded_resolve,
        require=require,
        run_local_evidence_path=run_local_evidence_path,
        state=state,
    )


def phase_binding_recovery_access():
    return repair_module.PhaseBindingRecoveryAccess(
        VERSION=VERSION,
        absolute_file=absolute_file,
        bound=bound,
        capsule_handoff=capsule_handoff,
        guarded_load=guarded_load,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        prior_lifecycle_event=prior_lifecycle_event,
        require=require,
        state=state,
        timestamp=timestamp,
    )


def author_identity_recovery_access():
    return repair_module.AuthorIdentityRecoveryAccess(
        absolute_file=absolute_file,
        bound=bound,
        guarded_load=guarded_load,
        guarded_names=guarded_names,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        require=require,
        state=state,
    )




def repair_phase(contract_path, value, repo, request, events, expected_current_agent=None):
    return repair_module.repair_phase(contract_path, value, repo, request, events, expected_current_agent, access=repair_phase_access())


def capsule_handoff(contract_path, value, repo, request, previous, events, current, fingerprint, slice_id=None):
    return repair_module.capsule_handoff(contract_path, value, repo, request, previous, events, current, fingerprint, slice_id, access=capsule_handoff_access())


def check_repair_capsule(contract_path, value, repo, path, events, current, fingerprint, slice_id=None, *,
                         require_local_manifest=False):
    return repair_module.check_repair_capsule(contract_path, value, repo, path, events, current, fingerprint, slice_id, require_local_manifest=require_local_manifest, access=check_repair_capsule_access())


def phase_binding_recovery(contract_path, value, repo, request, events, final):
    return repair_module.phase_binding_recovery(contract_path, value, repo, request, events, final, access=phase_binding_recovery_access())


def author_identity_recovery(contract_path, value, repo, request, events, final):
    return repair_module.author_identity_recovery(contract_path, value, repo, request, events, final, access=author_identity_recovery_access())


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
    return matrix_validation.slice_matrix(value, repo, item, path, final, absolute_file=absolute_file, bound=bound, guarded_load=guarded_load, proof=proof, require=require, state=state)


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
    access = review_budget_status_module.ReviewBudgetStatusAccess(
        GateFixLineage=GateFixLineage,
        SLICE_REVIEW_FIX_BUDGET=SLICE_REVIEW_FIX_BUDGET,
        absolute_file=absolute_file,
        bound=bound,
        budget_continuity=budget_continuity,
        check_event_seals=check_event_seals,
        check_related_budgets=check_related_budgets,
        contract=contract,
        guarded_load=guarded_load,
        guarded_sha=guarded_sha,
        historical_budget_used=historical_budget_used,
        history=history,
        manifest=manifest,
        pending_repo_recovery=pending_repo_recovery,
        pending_slice_recovery=pending_slice_recovery,
        prior_lifecycle_event=prior_lifecycle_event,
        read_policy=read_policy,
        repo_read_excludes=repo_read_excludes,
        repo_recovery_reservation_status=repo_recovery_reservation_status,
        require=require,
        review_budget=review_budget,
        slice_schedule=slice_schedule,
        source_names=source_names,
        state=state
    )
    return review_budget_status_module.review_budget_status(contract_path, repo, slice_id, access=access)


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


def slice_only_review_base_access():
    return review_packet_module.SliceOnlyReviewBaseAccess(
        VERSION=VERSION,
        absolute_file=absolute_file,
        audit_slice_history=audit_slice_history,
        budget_continuity=budget_continuity,
        declared_read_policy=declared_read_policy,
        event_manifest=event_manifest,
        guard_path=guard_path,
        guarded_history=guarded_history,
        guarded_load=guarded_load,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        in_scope=in_scope,
        manifest=manifest,
        read_policy=read_policy,
        require=require,
        source_names=source_names,
        state=state,
        timestamp=timestamp,
        with_read_policy=with_read_policy,
    )


def successor_review_base_access():
    return review_packet_module.SuccessorReviewBaseAccess(
        absolute_file=absolute_file,
        event_manifest=event_manifest,
        guard_path=guard_path,
        guarded_load=guarded_load,
        guarded_resolve=guarded_resolve,
        history=history,
        manifest=manifest,
        predecessor_review_audit=predecessor_review_audit,
        read_policy=read_policy,
        require=require,
        slice_only_review_base=slice_only_review_base,
        source_names=source_names,
        state=state,
        with_read_policy=with_read_policy,
    )


def packet_access():
    return review_packet_module.PacketAccess(
        VERSION=VERSION,
        absolute_file=absolute_file,
        contract=contract,
        criteria_for=criteria_for,
        guard_path=guard_path,
        guarded_load=guarded_load,
        history=history,
        manifest=manifest,
        pending_slice_recovery=pending_slice_recovery,
        read_policy=read_policy,
        repo_read_excludes=repo_read_excludes,
        require=require,
        require_unreserved=require_unreserved,
        scope_input=scope_input,
        seal_files=seal_files,
        source_names=source_names,
        state=state,
        successor_review_base=successor_review_base,
    )


def successor_review_packet_access():
    return review_packet_module.SuccessorReviewPacketAccess(
        absolute_file=absolute_file,
        bound=bound,
        check_seals=check_seals,
        guarded_load=guarded_load,
        guarded_sha=guarded_sha,
        manifest=manifest,
        repo_read_excludes=repo_read_excludes,
        require=require,
        run_local_evidence_path=run_local_evidence_path,
        state=state,
    )




def slice_only_review_base(value, repo, contract_path, scope, baseline_dir, *, startup=None, slice_id=None):
    return review_packet_module.slice_only_review_base(value, repo, contract_path, scope, baseline_dir, startup=startup, slice_id=slice_id, access=slice_only_review_base_access())


def successor_review_base(value, repo, contract_path, scope, baseline_dir, *, startup=None, lineage_cache=None):
    return review_packet_module.successor_review_base(value, repo, contract_path, scope, baseline_dir, startup=startup, lineage_cache=lineage_cache, access=successor_review_base_access())


def packet(contract_path, repo, scope_path, baseline_dir, out):
    return review_packet_module.packet(contract_path, repo, scope_path, baseline_dir, out, access=packet_access())


def successor_review_packet(value, repo, contract_path, scope, baseline_dir, final, review_result):
    return review_packet_module.successor_review_packet(value, repo, contract_path, scope, baseline_dir, final, review_result, access=successor_review_packet_access())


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
        guarded_bytes=guarded_bytes,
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
