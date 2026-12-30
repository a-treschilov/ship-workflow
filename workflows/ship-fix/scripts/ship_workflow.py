"""Versioned workflow validation; never executes checks or launches agents."""

from datetime import datetime, timezone
import copy
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
from functools import lru_cache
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
import time
from types import SimpleNamespace

import importlib.util

_spec = importlib.util.spec_from_file_location("workflow_state_helpers", Path(__file__).with_name("ship_state.py"))
state = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(state)

_helper_access_binding = None
_nested_access_binding = ContextVar("ship_nested_access_binding", default=None)


def configure_helper_binding(binding):
    """Retain the supervising controller's policy inside this helper process."""
    global _helper_access_binding
    state.configure_helper_binding(binding)
    require(_helper_access_binding is None or _helper_access_binding == state._helper_access_binding,
            "Helper access binding cannot change")
    _helper_access_binding = state._helper_access_binding


def helper_contract_binding(path, inherited_policy, expected_sha256):
    policies, expected_sha256 = state.controller_binding.merge(path, inherited_policy, expected_sha256)
    for binding in (_helper_access_binding, _nested_access_binding.get()):
        if binding is None:
            continue
        policies = tuple(dict.fromkeys((*binding["inherited_policy"], *policies)))
        if Path(path).absolute() == Path(binding["contract_path"]):
            selected = binding["contract_sha256"]
            if selected is not None:
                require(expected_sha256 in (None, selected), "Conflicting helper contract hash")
                expected_sha256 = selected
    return policies, expected_sha256
_spec = importlib.util.spec_from_file_location("workflow_store", Path(__file__).with_name("ship_store.py"))
store = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(store)
_spec = importlib.util.spec_from_file_location("workflow_slicer", Path(__file__).with_name("ship_slicer.py"))
slicer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(slicer)


# The helper must be shared even when this file is loaded through multiple aliases.
# Key it by installation path so independently installed snapshots stay isolated.
import _imp
import sys

_loader_path = Path(__file__).resolve().parent.parent / "lib" / "module_loader.py"
_loader_key = "ship_module_loader:" + str(_loader_path)
_imp.acquire_lock()
try:
    _loader = sys.modules.get(_loader_key)
    if _loader is None:
        _loader_spec = importlib.util.spec_from_file_location(_loader_key, _loader_path)
        _loader = importlib.util.module_from_spec(_loader_spec)
        _loader_spec.loader.exec_module(_loader)
        sys.modules[_loader_key] = _loader
finally:
    _imp.release_lock()


def _load_internal(name):
    """Load a bundled domain module beside the installed helper directory."""
    path = Path(__file__).resolve().parent.parent / "lib" / (name + ".py")
    return _loader.load("workflow_" + name, path)


scope = _load_internal("scope")
autonomy_scope = _load_internal("autonomy_scope")
check_paths = _load_internal("check_paths")
glob_regex = scope.glob_regex
in_scope = scope.in_scope
contract_rules = _load_internal("contract_rules")
repo_handoffs = _load_internal("repo_handoffs")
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
agent_operation_evidence = _load_internal("agent_operation_evidence")
non_git_inventory = _load_internal("non_git_inventory")
review_packet_module = _load_internal("review_packet")
review_evaluation = _load_internal("review_evaluation")
agent_review_proof_module = _load_internal("agent_review_proof")
agent_assessment_proof_module = _load_internal("agent_assessment_proof")
agent_matrix_refresh_proof_module = _load_internal("agent_matrix_refresh_proof")
fix_amendment_recheck_module = _load_internal("fix_amendment_recheck")
agent_implementation_proof_module = _load_internal("agent_implementation_proof")
agent_slice_implementation_proof_module = _load_internal("agent_slice_implementation_proof")
agent_slice_repair_proof_module = _load_internal("agent_slice_repair_proof")
agent_slice_gate_proof_module = _load_internal("agent_slice_gate_proof")
agent_slice_repo_repair_proof_module = _load_internal("agent_slice_repo_repair_proof")
slice_repo_repair_authorization_module = _load_internal("slice_repo_repair_authorization")
slice_repo_repair_reservation_module = _load_internal("slice_repo_repair_reservation")
slice_integration_matrix = _load_internal("slice_integration_matrix")
agent_repair_proof_module = _load_internal("agent_repair_proof")
agent_gate_repair_proof_module = _load_internal("agent_gate_repair_proof")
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
        agent_operation_seals=agent_operation_seals,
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



def non_git_inventory_access():
    return SimpleNamespace(state=state, read_policy=read_policy, guarded_sha=guarded_sha)


def validate_non_git_inventory(path, value, repo, *, current=False):
    journal = agent_implementation_proof_module.agent.operation_journal
    return non_git_inventory.validate_candidate(path, Path(value["_contract_path"]).parent, value, repo,
        workflow=non_git_inventory_access(), journal=journal, current=current,
        deadline=journal.autonomous_deadline(value["_contract_path"]))


def capture_non_git_inventory(value, repo):
    journal = agent_implementation_proof_module.agent.operation_journal
    return non_git_inventory.capture(value["repo_paths"][repo], Path(value["_contract_path"]).parent, value, repo,
        workflow=non_git_inventory_access(), deadline=journal.autonomous_deadline(value["_contract_path"]))


@lru_cache(maxsize=1)
def git_worktree_module(loader):
    return loader("git_worktree_inventory")


def validate_git_worktree_inventory(path, value, repo, *, current=False, verify_contents=True):
    journal = agent_implementation_proof_module.agent.operation_journal
    return git_worktree_module(_load_internal).validate_candidate(path, Path(value["_contract_path"]).parent, value, repo,
        workflow=non_git_inventory_access(), journal=journal, current=current, verify_contents=verify_contents,
        deadline=journal.autonomous_deadline(value["_contract_path"]))


def capture_git_worktree_inventory(value, repo):
    journal = agent_implementation_proof_module.agent.operation_journal
    return git_worktree_module(_load_internal).capture(value["repo_paths"][repo], Path(value["_contract_path"]).parent,
        value, repo, workflow=non_git_inventory_access(), deadline=journal.autonomous_deadline(value["_contract_path"]))


def git_worktree_projection(*args, **kwargs):
    return git_worktree_module(_load_internal).require_scoped_projection(*args, **kwargs)


def git_worktree_classify(*args, **kwargs):
    return git_worktree_module(_load_internal).classify_unowned(*args, **kwargs)


def fresh_non_git_inventory(value, repo, event, *, allow_pending_archive=False):
    """Revalidate a bound complete worktree against its sealed observation."""
    if event.get("git_worktree_inventory_path") is not None:
        path = event.get("git_worktree_observation_path")
        require(isinstance(path, str), "Git worktree source observation is missing")
        record = guarded_load(absolute_file(path, value), value)
        require(event.get("artifact_hashes", {}).get(path) == guarded_sha(path, value)
                and isinstance(record, dict) and record.get("run_id") == value["run_id"]
                and record.get("repo") == repo and record.get("inventory_sha256") == event.get("git_worktree_inventory_sha256"),
                "Git worktree source observation changed")
        observed = record.get("source")
        git_worktree_module(_load_internal).validate_manifest(observed, state=state)
        current = capture_git_worktree_inventory(value, repo)
        if value.get("_archive", {}).get("status") == "archived":
            observed, current = non_git_archive_projection(value, repo, observed, current)
        elif allow_pending_archive and not state.same_source(current, observed, repo_read_excludes(value, repo)):
            observed, current = non_git_pending_archive_projection(value, repo, observed, current)
            state.match_source(current, observed, repo_read_excludes(value, repo))
            return True
        state.match_source(current, observed, repo_read_excludes(value, repo))
        return False
    if event.get("source_repository_kind") != "non-git":
        return
    require(value.get("telemetry_policy", {}).get("non_git_inventory_required") is True,
            "Unexpected non-Git inventory binding")
    path = event.get("non_git_observation_path")
    require(isinstance(path, str), "Non-Git source observation is missing")
    record = guarded_load(absolute_file(path, value), value)
    require(event.get("artifact_hashes", {}).get(path) == guarded_sha(path, value)
            and isinstance(record, dict) and record.get("run_id") == value["run_id"]
            and record.get("repo") == repo and record.get("inventory_sha256") == event.get("non_git_inventory_sha256"),
            "Non-Git source observation changed")
    observed = record.get("source")
    non_git_inventory.validate_manifest(observed, state=state)
    current = capture_non_git_inventory(value, repo)
    if value.get("_archive", {}).get("status") == "archived":
        observed, current = non_git_archive_projection(value, repo, observed, current)
    elif allow_pending_archive and not state.same_source(current, observed, repo_read_excludes(value, repo)):
        observed, current = non_git_pending_archive_projection(value, repo, observed, current)
        state.match_source(current, observed, repo_read_excludes(value, repo))
        return True
    state.match_source(current, observed, repo_read_excludes(value, repo))
    return False


def non_git_pending_archive_projection(value, repo, observed, current):
    """Permit only pending, independently reviewed archive candidates during reconciliation."""
    require(value.get("workflow") == "ship", "Archive reconciliation requires a ship run")
    contract_path = Path(value["_contract_path"])
    certificate = contract_path.parent / "completion.json"
    certificate_hash = guarded_sha(certificate, value)
    index = _load_internal("autonomous_index_review")
    guard = _load_internal("archive_certificate_guard")
    base = "auto-index-review-" + certificate_hash
    operations = contract_path.parent / "operations"
    root = Path(observed["repo_path"])
    names = state.PathNames(root, repo_read_excludes(value, repo))
    changed = names.changed(observed, current, missing=state.MISSING)
    candidates = set()
    limit = value.get("autonomy", {}).get("technical_retries", 0)
    for number in range(limit + 1):
        identifier = base if number == 0 else base + "-retry-" + str(number)
        task_path = operations / (identifier + "-task.json")
        guard_path(task_path, value)
        if not guarded_exists(task_path, value):
            continue
        task = index.phase.agent_operation.load_task(operations, identifier, check_live_role=False)
        declaration, _ = index.journal.read(operations / (identifier + "-dispatch.json"))
        start, _ = index.journal.read(contract_path.parent / "telemetry" / (identifier + "-start.json"))
        index.phase.agent_operation.validate_dispatch(task, declaration, start)
        context = index.recorded_context(task.get("prompt"))
        preparation = Path(context.get("PREPARATION_PATH", ""))
        inventory_path = Path(context.get("INVENTORY_PATH", ""))
        archive = contract_path.parent / "archive"
        require(preparation.parent == archive and inventory_path.parent == archive,
                "Invalid pending archive review paths")
        inventory = guarded_load(inventory_path, value)
        inventory_hash = guarded_sha(inventory_path, value)
        expected = index.context_for(contract_path, value, certificate_hash, preparation, inventory_path, inventory_hash)
        require(context == expected and task.get("prompt") == index.prompt_for(expected, contract_path, identifier)
                and task.get("role") == "plan-checker" and task.get("session_id") is None
                and inventory_path.name == "indexes-" + state.digest(inventory) + ".json"
                and inventory.get("run_id") == value["run_id"]
                and inventory.get("preparation_path") == str(preparation)
                and inventory.get("preparation_sha256") == expected["PREPARATION_SHA256"],
                "Pending archive review binding changed")
        index.inventory_paths(inventory, contract_path, value)
        for row in inventory["documents"]:
            path = Path(row["path"])
            require(path.is_absolute(), "Invalid pending archive candidate")
            if path.is_relative_to(root) and path != root:
                key = names.key(path.relative_to(root).as_posix())
                if key in changed:
                    require(guard.eligible(path, contract_path, value, workflow=index.workflow),
                            "Pending archive candidate overlaps certified source")
                    candidates.add(key)
    require(candidates, "No bound archive review can reconcile changed metadata")
    require(changed <= candidates, "Unregistered non-Git source changed outside pending archive candidates")
    def project(manifest):
        files = {path: item for path, item in manifest["files"].items() if names.key(path) not in changed}
        base = {"repo_path": manifest["repo_path"], "head": manifest["head"], "files": files}
        return {**base, "fingerprint": state.digest(base)}
    return project(observed), project(current)


def non_git_archive_projection(value, repo, observed, current):
    """Project only independently verified archive metadata out of a source comparison."""
    contract_path = Path(value["_contract_path"])
    archived = verify_archived_plan(contract_path, value)
    require(archived.get("status") == "archived", "Archive publication is not sealed")
    module = _archive_history_module
    active, _ = module.transaction.read_record(contract_path.parent / "archive/active-transaction.json", value,
                                                workflow=module.workflow)
    intent, digest = module.transaction.read_record(Path(active["transaction_path"]), value, workflow=module.workflow)
    require(digest == active.get("transaction_sha256") == archived.get("transaction_sha256"),
            "Archive transaction changed during source comparison")
    guard = _load_internal("archive_certificate_guard")
    root = Path(observed["repo_path"])
    paths = [intent["source_path"], intent["destination_path"], *(row["path"] for row in intent["updates"])]
    selection, selection_sha = module.transaction.read_record(Path(intent["selection_path"]), value, workflow=module.workflow)
    require(selection_sha == intent["selection_sha256"], "Archived index selection changed during source comparison")
    ignored = selection.get("result", {}).get("ignored_paths", []) if isinstance(selection, dict) else []
    require(isinstance(ignored, list) and all(isinstance(item, str) for item in ignored),
            "Invalid archived index selection")
    paths.extend(path for path in ignored if guard.eligible(Path(path), contract_path, value, workflow=module.workflow))
    for path in paths:
        require(guard.eligible(Path(path), contract_path, value, workflow=module.workflow),
                "Archive metadata overlaps certified source")
    names = state.PathNames(root, repo_read_excludes(value, repo))
    excluded = {names.key(Path(path).relative_to(root).as_posix()) for path in paths
                if Path(path).is_relative_to(root) and Path(path) != root}
    def project(manifest):
        files = {path: item for path, item in manifest["files"].items() if names.key(path) not in excluded}
        base = {"repo_path": manifest["repo_path"], "head": manifest["head"], "files": files}
        return {**base, "fingerprint": state.digest(base)}
    return project(observed), project(current)


def audit_inventory_event(contract_path, value, repo, event, index, path, candidate, *, prefix, kind, directory, module, label):
    """Audit one sealed full-worktree observation without rereading live source."""
    inventory_key = prefix + "_inventory_path"
    digest_key = prefix + "_inventory_sha256"
    observation_key = prefix + "_observation_path"
    unowned_key = prefix + "_unowned_paths"
    require(event.get("source_repository_kind") == kind and event.get(inventory_key) == path
            and event.get(digest_key) == candidate["inventory_sha256"]
            and event.get("baseline_dir") == candidate["baseline_dir"]
            and event.get("artifact_hashes", {}).get(path) == candidate["inventory_sha256"],
            "Historical " + label + " inventory binding changed")
    if index == 0:
        observed = candidate["source"]
    else:
        observation_path = event.get(observation_key)
        require(isinstance(observation_path, str), "Historical " + label + " observation is missing")
        path_obj = absolute_file(observation_path, value)
        require(path_obj.parent == Path(contract_path).parent / repo / directory,
                "Historical " + label + " observation is not run-local")
        record = guarded_load(path_obj, value)
        require(state.capture_bytes(path_obj) == (json.dumps(record, indent=2, ensure_ascii=True) + "\n").encode(),
                "Historical " + label + " observation is not canonical")
        require(isinstance(record, dict) and set(record) == {"schema_version", "run_id", "repo", "inventory_sha256", "source"}
                and type(record.get("schema_version")) is int and record["schema_version"] == 1
                and record.get("run_id") == value["run_id"] and record.get("repo") == repo
                and record.get("inventory_sha256") == candidate["inventory_sha256"]
                and path_obj.name == "source-" + state.digest(record) + ".json"
                and event.get("artifact_hashes", {}).get(observation_path) == guarded_sha(path_obj, value),
                "Historical " + label + " observation binding changed")
        observed = record.get("source")
    scoped = event_manifest(value, repo, event)
    module.require_scoped_projection(observed, scoped, state=state, read_excludes=repo_read_excludes(value, repo))
    if kind == "git":
        unowned, protected = module.classify_unowned(candidate["source"], observed, event.get("scope", []), scoped,
                                                      state=state, read_excludes=repo_read_excludes(value, repo))
        require(event.get("git_worktree_protected_paths", []) == protected, "Historical protected Git paths changed")
    else:
        unowned = module.unowned_changes(candidate["source"], observed, event.get("scope", []),
                                        state=state, read_excludes=repo_read_excludes(value, repo))
    if unowned:
        require(event.get("status") == "blocked" and event.get(unowned_key) == unowned,
                "Historical " + label + " source contains unregistered changes")
    else:
        require(not event.get(unowned_key), "Unexpected historical unregistered source paths" if kind == "non-git"
                else "Unexpected historical unregistered Git paths")


def audit_non_git_inventory(contract_path, value, repo, events, index, cache):
    """Audit complete historical observations without rereading today's repository."""
    value = {**value, "_contract_path": str(contract_path)}
    initial = events[0][2]
    path = initial.get("non_git_inventory_path")
    required = value.get("telemetry_policy", {}).get("non_git_inventory_required") is True
    if path is None:
        require(not required or initial.get("source_repository_kind") == "git",
                "Historical non-Git inventory is missing")
        if required:
            require(events[index][2].get("source_repository_kind") == "git", "Historical repository kind changed")
        return
    require(required and initial.get("source_repository_kind") == "non-git",
            "Unexpected historical non-Git inventory")
    if path not in cache:
        cache[path] = validate_non_git_inventory(path, value, repo)
    audit_inventory_event(contract_path, value, repo, events[index][2], index, path, cache[path],
                          prefix="non_git", kind="non-git", directory="inventory-observations",
                          module=non_git_inventory, label="non-Git")


def audit_git_worktree_inventory(contract_path, value, repo, events, index, cache):
    value = {**value, "_contract_path": str(contract_path)}
    initial = events[0][2]
    path = initial.get("git_worktree_inventory_path")
    event = events[index][2]
    if path is None:
        require("git_worktree_inventory_path" not in event and "git_worktree_inventory_sha256" not in event
                and "git_worktree_observation_path" not in event,
                "Unexpected historical Git worktree inventory")
        return
    require(initial.get("source_repository_kind") == "git" and not value.get("slice_schedules", {}).get(repo),
            "Unexpected Git worktree inventory")
    if path not in cache:
        cache[path] = validate_git_worktree_inventory(path, value, repo, verify_contents=False)
    audit_inventory_event(contract_path, value, repo, event, index, path, cache[path],
                          prefix="git_worktree", kind="git", directory="git-inventory-observations",
                          module=git_worktree_module(_load_internal), label="Git worktree")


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
        agent_repair_proof=agent_repair_proof,
        agent_gate_repair_proof=agent_gate_repair_proof,
        agent_matrix_refresh_proof=agent_matrix_refresh_proof,
        amendment_recheck_gap=amendment_recheck_gap,
        git_adoption_proof=git_adoption_proof,
        non_git_inventory_validate=validate_non_git_inventory,
        git_worktree_inventory_validate=validate_git_worktree_inventory,
        git_worktree_inventory_capture=capture_git_worktree_inventory,
        git_worktree_inventory_projection=git_worktree_projection,
        git_worktree_inventory_classify=git_worktree_classify,
        non_git_inventory_capture=capture_non_git_inventory,
        non_git_inventory_unowned=non_git_inventory.unowned_changes,
        non_git_inventory_projection=non_git_inventory.require_scoped_projection,
        require_independent_author=require_independent_author,
        autonomy_scope=autonomy_scope,
        validate_slice_source_scope=validate_slice_source_scope,
        validate_git_slice_baselines=validate_git_slice_baselines,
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
        gate_retry_proof=gate_retry_proof,
        guarded_load=guarded_load,
        guarded_history=guarded_history,
        guarded_resolve=guarded_resolve,
        guarded_sha=guarded_sha,
        has_bound_pre_review=has_bound_pre_review,
        history=history,
        implementation_proof=implementation_proof,
        slice_integration_proof=slice_integration_proof,
        manifest=manifest,
        match_delivery_reference=match_delivery_reference,
        matrix=matrix,
        pending_repo_recovery=pending_repo_recovery,
        pending_slice_repo_recovery=pending_slice_repo_recovery,
        pending_slice_plan_gap=pending_slice_plan_gap,
        pending_slice_failed_check=pending_slice_failed_check,
        phase_binding_recovery=phase_binding_recovery,
        preflight=preflight,
        pre_review_retry_proof=pre_review_retry_proof,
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
        slice_plan_gap_recovery=slice_plan_gap_recovery,
        slice_failed_check_recovery=slice_failed_check_recovery,
        slicer=slicer,
        source_names=source_names,
        stale_binding=stale_binding,
        state=state,
        successor_review_base=successor_review_base,
        successor_review_packet=successor_review_packet,
        transition_inputs=transition_inputs,
        validate_history=validate_history,
        validate_repo_finding_freshness=validate_repo_finding_freshness,
        validate_repo_handoff_consumption=validate_repo_handoff_consumption,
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
        agent_operation_seals=agent_operation_seals,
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
        pending_slice_repo_recovery=pending_slice_repo_recovery,
        pending_slice_plan_gap=pending_slice_plan_gap,
        pending_slice_failed_check=pending_slice_failed_check,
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
        slice_implementation_proof=slice_implementation_proof,
        slice_repair_proof=slice_repair_proof,
        slice_gate_repair_proof=slice_gate_repair_proof,
        slice_pre_review_retry_proof=slice_pre_review_retry_proof,
        slice_repo_repair_proof=slice_repo_repair_proof,
        slice_plan_gap_proof=slice_plan_gap_proof,
        slice_failed_check_proof=slice_failed_check_proof,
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
        audit_agent_implementation=audit_agent_implementation,
        audit_agent_repair=audit_agent_repair,
        audit_agent_gate_repair=audit_agent_gate_repair,
        audit_agent_review=audit_agent_review,
        audit_agent_assessment=audit_agent_assessment,
        audit_agent_matrix_refresh=audit_agent_matrix_refresh,
        audit_autonomy_scope=audit_autonomy_scope,
        audit_non_git_inventory=audit_non_git_inventory,
        audit_git_worktree_inventory=audit_git_worktree_inventory,
        audit_static_preflight=audit_static_preflight,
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
        slice_plan_gap_recovery=slice_plan_gap_recovery,
        slice_failed_check_recovery=slice_failed_check_recovery,
        slicer=slicer,
        state=state,
        validate_repo_finding_freshness=validate_repo_finding_freshness,
        validate_repo_partial_retry=validate_repo_partial_retry,
        validate_autonomy=validate_autonomy,
        validate_repo_handoff_consumption=validate_repo_handoff_consumption,
        with_read_policy=with_read_policy,
    )


def amendments_access():
    return amendments.AmendmentsAccess(
        VERSION=VERSION,
        absolute_file=absolute_file,
        agent_operation_seals=agent_operation_seals,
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



_archive_history_module = None


def verify_archived_plan(path, value):
    global _archive_history_module
    if _archive_history_module is None:
        source = Path(__file__).resolve().parent.parent / "lib/archive_history.py"
        spec = importlib.util.spec_from_file_location("ship_workflow_archive_history", source)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _archive_history_module = module
    return _archive_history_module.verify(path, value)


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
        repo_handoffs=repo_handoffs,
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
        validate_autonomous_slicer=validate_autonomous_slicer,
        verify_archived_plan=verify_archived_plan,
        with_read_policy=with_read_policy,
    )


_autonomous_slicer_candidate = None


def validate_autonomous_slicer(contract_path, value, *, draft=False):
    global _autonomous_slicer_candidate
    if _autonomous_slicer_candidate is None:
        _autonomous_slicer_candidate = _load_internal("autonomous_slicer_candidate")
    module = _autonomous_slicer_candidate
    return module.validate(contract_path, value, guard_path=guard_path, guarded_resolve=guarded_resolve, guarded_load=guarded_load,
                           guarded_sha=guarded_sha, guarded_exists=guarded_exists, require=require, draft=draft)



def slice_coordination_access():
    return slice_coordination.SliceCoordinationAccess(
        SLICE_TRANSITIONS=SLICE_TRANSITIONS,
        VERSION=VERSION,
        absolute_file=absolute_file,
        applied_findings=applied_findings,
        audit_review_deferral=audit_review_deferral,
        audit_slice_history=audit_slice_history,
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
        verify_autonomous_integration_authorization=verify_autonomous_integration_authorization,
        verify_autonomous_reconciliation=verify_autonomous_reconciliation,
        verify_autonomous_plan_gap_authorization=verify_autonomous_plan_gap_authorization,
        verify_slice_plan_gap_checkpoint=verify_slice_plan_gap_checkpoint,
        verify_slice_plan_gap_edits=verify_slice_plan_gap_edits,
        verify_failed_check_authorization=verify_failed_check_authorization,
        verify_failed_check_checkpoint=verify_failed_check_checkpoint,
        verify_failed_check_edits=verify_failed_check_edits,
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


def validate_autonomy(value):
    return contract_rules.validate_autonomy(value, state=state, require=require)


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
    """Enumerate slice scope without opening excluded paths or following directories through symlinks."""
    root = guarded_resolve(value["repo_paths"][repo], value)
    tables = state.policy_tables(read_policy(value), pinned=True)
    names = source_names(value, repo)
    found = set()
    visited = set()
    run = guarded_resolve(Path(value["_contract_path"]).parent, value) if value.get("_contract_path") else None
    reserved = non_git_inventory.reserved_workflow_directories(run) if run is not None else set()
    if run is not None:
        require(root != run and not root.is_relative_to(run), "Repository cannot be inside the active run")
        reserved.add(run)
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
                    if name == ".git":
                        continue
                    path = directory / name
                    try:
                        state.check_path_exclusions(path, tables)
                    except ValueError as error:
                        if str(error) == "Path intersects read_excludes":
                            continue
                        raise
                    mode = os.stat(name, dir_fd=descriptor, follow_symlinks=False).st_mode
                    if path in reserved and stat.S_ISDIR(mode):
                        continue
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
        for path in reserved if prefix else ():
            if candidate == path:
                state.check_path_exclusions(path, tables)
                try:
                    mode = state.capture_lstat(path).st_mode
                except FileNotFoundError:
                    raise ValueError("Slice scope cannot target reserved workflow history") from None
                require(not stat.S_ISDIR(mode), "Slice scope cannot target reserved workflow history")
            else:
                require(not candidate.is_relative_to(path), "Slice scope cannot target reserved workflow history")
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


def publish_once(path, payload, value, *, temporary_path=None, before_link=None):
    policies = read_policy(value)
    path = state.guard_excluded_paths(path.absolute(), policies, pinned=bool(policies))
    temporary = state.guard_excluded_paths(temporary_path or path.parent / (".setup-replacement-" + secrets.token_hex(16)),
                                           policies, pinned=bool(policies))
    require(temporary.parent == path.parent, "Temporary file must share the destination directory")
    parent_path = guarded_resolve(path.parent, value)
    state.publish_once(parent_path / path.name, lambda handle: handle.write(payload), pinned=True,
                       temporary_path=parent_path / temporary.name, sync=True, before_link=before_link)


def mark_work_started(contract_path, repo=None, *, before_link=None, deadline=None):
    """Record that an external helper may perform work after releasing the run lock."""
    initial = state.load(contract_path)
    require(isinstance(initial, dict), "Invalid contract")
    root = guarded_resolve(contract_path, initial).parent
    state.guard_excluded_paths(root, read_policy(initial), pinned=bool(read_policy(initial)))
    with ExitStack() as stack:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, fd)
        if deadline is None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        else:
            while True:
                if datetime.now(timezone.utc) >= deadline:
                    raise TimeoutError("Original autonomous deadline reached while waiting for run lock")
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(.05)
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
                                             "contract_sha256": guarded_sha(contract_path, value)}), value,
                         before_link=before_link)


@contextmanager
def prepare_run_artifact(contract_path, repo=None, *, nonblocking=False):
    value = state.load(contract_path)
    root = guarded_resolve(contract_path, value).parent
    policies = read_policy(value)
    state.guard_excluded_paths(root, policies, pinned=bool(policies))
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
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


def amended_execution_binding(value, repo, record, criterion, *, historical=False, snapshots=None):
    return amendments.amended_execution_binding(value, repo, record, criterion, historical=historical,
                                                 access=amendments_access(), snapshots=snapshots)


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


def require_independent_author(contract_path, value, author, pending_gap=None):
    """Prevent a new author from invalidating recorded review or checker independence."""
    state.text(author, "repair author agent ID")
    _load_internal("static_check_proof").require_independent_author({**value, "_contract_path": str(contract_path)}, author)
    root = Path(contract_path).parent
    paths = {pending_gap} if pending_gap else set()
    reviewer_ids = set()
    for candidate in value["repos"]:
        for _, _, event in history(root / candidate, value):
            if event.get("agent_review_phase_id"):
                reviewer_ids.add(event["agent_review_phase_id"])
            for field in ("assessment_path", "gap_assessment_path"):
                if event.get(field):
                    paths.add(event[field])
    for path in paths:
        assessment_record = guarded_load(absolute_file(path, value), value)
        identifier = assessment_record.get("agent_checker_phase_id") if isinstance(assessment_record, dict) else None
        if identifier is None:
            continue
        require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier), "Invalid checker phase ID")
        end_path = root / "telemetry" / (identifier + "-end.json")
        end = guarded_load(absolute_file(end_path, value), value)
        require(isinstance(end, dict) and end.get("phase") == "checker" and end.get("event") == "phase-end"
                and isinstance(end.get("agent_id"), str) and end["agent_id"] != author,
                "Repair author must be independent of prior reviewers and checkers")
    for identifier in reviewer_ids:
        require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier), "Invalid reviewer phase ID")
        end = guarded_load(absolute_file(root / "telemetry" / (identifier + "-end.json"), value), value)
        require(isinstance(end, dict) and end.get("phase") == "review" and end.get("event") == "phase-end"
                and isinstance(end.get("agent_id"), str) and end["agent_id"] != author,
                "Repair author must be independent of prior reviewers and checkers")


def continuity_declarations(value, *, historical=False):
    return continuity_service().continuity_declarations(value, historical=historical)


def contract(path, *, draft=None, pending_replacement=None, inherited_policy=(), excluded_related_runs=(), related_inputs=None, lineage_cache=None, slicer_draft=False, bootstrap_source=None, expected_sha256=None):
    inherited_policy, expected_sha256 = helper_contract_binding(path, inherited_policy, expected_sha256)
    return contract_validation.contract(path, draft=draft, pending_replacement=pending_replacement, inherited_policy=inherited_policy, excluded_related_runs=excluded_related_runs, related_inputs=related_inputs, lineage_cache=lineage_cache, slicer_draft=slicer_draft, bootstrap_source=bootstrap_source, expected_sha256=expected_sha256, access=contract_validation_access())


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
                                               guarded_sha, guarded_load, contract_rules.is_autonomous_prerequisite)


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


def agent_operation_seals(contract_path, value, end):
    return agent_operation_evidence.sealed_paths(contract_path, value, end, state=state,
                                                  read_policy=read_policy, require=require)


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
          delivery=UNSPECIFIED_DELIVERY, record_snapshot=None, execution_snapshots=None):
    return evidence_proof_service().proof(value, repo, path, final, identifier, producer, expected_status,
                                          historical_seals=historical_seals, delivery=delivery,
                                          record_snapshot=record_snapshot, execution_snapshots=execution_snapshots)


def gate_failure_proof(value, repo, path, previous, *, historical_seals=None):
    return evidence_proof_service().gate_failure_proof(value, repo, path, previous, historical_seals=historical_seals)


def sealed_gate_failure_proof(value, repo, path, previous):
    """Recheck the unchanged failure artifacts after an authorized writer may have edited source."""
    record = guarded_load(absolute_file(path, value), value)
    hashes = record.get("artifact_hashes") if isinstance(record, dict) else None
    require(isinstance(hashes, dict), "Gate failure lacks artifact seals")
    seals = {**hashes, str(path): guarded_sha(path, value)}
    check_seals(seals, value)
    return gate_failure_proof(value, repo, path, previous, historical_seals=seals)


def finding_proof(value, repo, path, final, identifier, kind, historical_seals=None):
    return evidence_proof_service().finding_proof(value, repo, path, final, identifier, kind, historical_seals)


def applied_findings(value, repo, path, review_path, final, historical_seals=None):
    return evidence_proof_service().applied_findings(value, repo, path, review_path, final, historical_seals)


def check_set(value, repo, group, paths, final, *, delivery=UNSPECIFIED_DELIVERY, slice_id=None):
    if group in {"preflight_checks", "pre_review_checks", "required_gates"} and any(item.get("kind") == "static" for item in value[group][repo]):
        require(isinstance(paths, list), f"Missing {group} evidence")
        sealed = []
        for item in value[group][repo]:
            matches = [p for p in paths if item["id"] in {claim.get("id") for claim in
                       guarded_load(absolute_file(p, value), value).get("claims", [])}]
            require(matches, f"Missing check: {item['id']}")
            record = guarded_load(absolute_file(matches[-1], value), value)
            if item["kind"] == "static" and record.get("producer") == "checker" and record.get("static_check_phase_id"):
                require(record.get("static_check_slice_id") == slice_id, "Static inspection belongs to a different slice")
                options = {"delivery": delivery} if group != "preflight_checks" else {}
                sealed += _load_internal("static_check_proof").validate(value, repo, matches[-1], final, item["id"], **options)
            else:
                sealed += proof(value, repo, matches[-1], final, item["id"], "orchestrator", delivery=delivery)
        return sealed
    return evidence_proof_service().check_set(value, repo, group, paths, final, delivery=delivery)


def audit_static_preflight(contract_path, value, repo, event, slice_id=None):
    """Recheck sealed static check operations against later authors."""
    value = {**value, "_contract_path": str(contract_path)}
    if event.get("status") == "ready" and event.get("preflight_path"):
        report = guarded_load(absolute_file(event["preflight_path"], value), value)
        paths = report.get("evidence_paths", []) if isinstance(report, dict) else []
        prerequisites = report.get("prerequisite_evidence_paths", {}) if isinstance(report, dict) else {}
        if isinstance(prerequisites, dict):
            paths = [*paths, *prerequisites.values()]
        group, source, delivery = "preflight_checks", event["initial_manifest"], None
    elif event.get("status") == "pre-review-passed" and event.get("pre_review_evidence_paths"):
        paths = event["pre_review_evidence_paths"]
        group, source = "pre_review_checks", event.get("pre_review_source_manifest", event["source_manifest"])
        path = event.get("deliverable_manifest_path")
        item = selected_slice(value, repo, slice_id, value.get("slice_schedules", {}).get(repo, {}).get("path")) if slice_id is not None else None
        selected, _ = deliverable_selection(value, repo, slice_item=item)
        delivery = {"path": path, "sha256": guarded_sha(path, value)} if path and selected and staged_deliverables(value, repo) else None
    elif event.get("status") == "gates-passed" and event.get("gate_evidence_paths"):
        paths = event["gate_evidence_paths"]
        group, source = "required_gates", event["source_manifest"]
        path = event.get("deliverable_manifest_path")
        delivery = {"path": path, "sha256": guarded_sha(path, value)} if path and staged_deliverables(value, repo) else None
    else:
        return
    items = list(value.get(group, {}).get(repo, []))
    if group == "preflight_checks":
        items.extend(item for item in value.get("prerequisites", [])
                     if item.get("repo") == repo and contract_rules.is_autonomous_prerequisite(item))
    for item in items:
        if item.get("kind") != "static":
            continue
        for path in paths:
            record = guarded_load(absolute_file(path, value), value)
            if (record.get("producer") == "checker" and record.get("static_check_phase_id")
                    and item["id"] in {claim.get("id") for claim in record.get("claims", [])}):
                require(record.get("static_check_slice_id") == slice_id, "Historical static inspection belongs to a different slice")
                captured = manifest(value, repo, source)
                options = {"delivery": delivery} if group != "preflight_checks" else {}
                _load_internal("static_check_proof").validate(value, repo, path, captured, item["id"],
                    historical_seals=event.get("artifact_hashes", {}), **options)


def has_bound_pre_review(value, repo):
    return staged_deliverables(value, repo) or any(
        check.get("external_input_stores") or
        (check.get("kind") == "static" and check.get("input_paths")) or
        (value.get("telemetry_policy", {}).get("local_input_binding_required") and check.get("input_paths"))
        for check in value["pre_review_checks"][repo])


def has_bound_gates(value, repo):
    return has_bound_pre_review(value, repo) or any(
        check.get("external_input_stores") or
        (check.get("kind") == "static" and check.get("input_paths")) or
        (value.get("telemetry_policy", {}).get("local_input_binding_required") and check.get("input_paths"))
        for check in value["required_gates"][repo])


def recheck_pre_review(value, repo, event, final, delivery):
    if has_bound_pre_review(value, repo):
        path = event.get("pre_review_source_manifest") if event.get("slice_id") else None
        if path:
            require(event.get("artifact_hashes", {}).get(path) == guarded_sha(path, value),
                    "Slice pre-review source seal changed")
            final = manifest(value, repo, path)
            if value.get("_contract_path"):
                events = history(Path(value["_contract_path"]).parent / repo, value)
                require(events and events[0][2].get("status") == "initialized", "Missing initialized repository scope")
                initial = events[0][2]
                final = fresh(value, repo, path, sorted(set(event.get("touched", [])) | set(initial.get("source_scope", []))),
                              initial.get("excludes", []))
        return check_set(value, repo, "pre_review_checks", event.get("pre_review_evidence_paths"), final,
                         delivery=delivery, slice_id=event.get("slice_id"))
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


def amendment_recheck_gap(contract_path, value, repo, previous, events, *, as_of=None):
    path = previous.get("assessment_path")
    verified = [event for _, _, event in events if event.get("status") == "verified"
                and event.get("assessment_path") == path and not event.get("fix_requirement_amendment_applied")
                and not event.get("budget_grant_applied")]
    require(verified, "Amendment recheck lacks the verified assessment boundary")
    records = value.get("_fix_amendments")
    if records is None:
        records = fix_amendment_records(contract_path, {**value, "_contract_path": str(contract_path)})
    access = SimpleNamespace(require=require, absolute_file=absolute_file, guarded_sha=guarded_sha,
                             guarded_load=guarded_load, timestamp=timestamp)
    return fix_amendment_recheck_module.gap(value, repo, previous, records, workflow=access,
                                            verified_at=verified[0]["at"], as_of=as_of)


def recorded_binding_recheck(value, repo, event, previous, *, slice=False, contract_path=None, events=None):
    if event.get("status") != "edited-unverified" or event.get("action") not in {"binding-recheck", "amendment-recheck"}:
        return False
    if event.get("action") == "amendment-recheck":
        require(not slice and contract_path is not None and events is not None,
                "Historical amendment recheck lacks its repository history")
        gap = amendment_recheck_gap(contract_path, value, repo, previous, events, as_of=event["at"])
        expected = {key: gap[key] for key in ("assessment_path", "assessment_sha256", "criterion_ids", "amendment_sha256s")}
        require(gap["criterion_ids"] and event.get("amendment_recheck") == expected
                and all(event.get("artifact_hashes", {}).get(path) == guarded_sha(path, value) for path in gap["paths"]),
                "Historical amendment recheck lacks its approved criteria")
        require(state.same_source(event_manifest(value, repo, previous), event_manifest(value, repo, event),
                                  repo_read_excludes(value, repo)), "Historical amendment recheck changed source")
        return True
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


def retry_evidence_location(contract_path, value, repo, state_hash, group, stage, output, evidence_paths):
    static_dir = Path(contract_path).parent / "static-checks" / repo / ("auto-static-" + stage + "-" + state_hash)
    static_paths = {str(static_dir / (state.digest(item["id"]) + "-evidence.json")) for item in value[group][repo]
                    if item.get("kind") == "static"}
    return (isinstance(evidence_paths, list) and all(isinstance(path, str) and
            (Path(path).parent == output or path in static_paths) for path in evidence_paths))


def check_retry_proof(contract_path, value, repo, previous_path, binding, evidence_paths, *, kind):
    """Bind each retired launch or corrected failure to the successful check."""
    require(isinstance(binding, dict) and {"successful_phase", "retired_phases"} <= set(binding)
            and set(binding) <= {"successful_phase", "retired_phases", "recovery_requests"}
            and isinstance(binding["successful_phase"], str), "Invalid check retry binding")
    state_hash = guarded_sha(previous_path, value)
    base = ("auto-pre-review-" if kind == "pre-review" else "auto-gates-") + state_hash
    match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", binding["successful_phase"])
    technical = (value.get("autonomy") or {}).get("technical_retries", 0)
    recovery_limit = (value.get("autonomy") or {}).get("recovery_retries", 0)
    require(match is not None and int(match.group(1)) <= technical + recovery_limit,
            "Invalid successful check retry phase")
    expected = [base if number == 0 else base + "-retry-" + str(number) for number in range(int(match.group(1)))]
    require(binding["retired_phases"] == expected, "Check retry history is incomplete")
    output = Path(contract_path).parent / kind / repo / binding["successful_phase"]
    group = "pre_review_checks" if kind == "pre-review" else "required_gates"
    require(retry_evidence_location(contract_path, value, repo, state_hash, group, kind, output, evidence_paths),
            "Check evidence does not bind the successful retry")
    module = _load_internal("preflight_preintent_retry" if kind == "pre-review" else "gate_preintent_retry")
    journal = agent_implementation_proof_module.agent.operation_journal
    facade = SimpleNamespace(guard_path=guard_path, guarded_sha=guarded_sha, guarded_load=guarded_load,
                             read_policy=read_policy)
    recovered = binding.get("recovery_requests", {})
    require(isinstance(recovered, dict) and set(recovered) <= set(expected)
            and ("recovery_requests" not in binding or bool(recovered)), "Invalid check recovery binding")
    require(len(expected) - len(recovered) <= technical, "Check technical retry budget exceeded")
    ledger = _load_internal("recovery_ledger") if recovered else None
    gate_module = ledger.probe.gates_module() if ledger else None
    paths = []
    for identifier in expected:
        if identifier in recovered:
            item = ledger.successful(contract_path, value, repo, state_hash, identifier,
                                     workflow=gate_module.workflow, journal=gate_module.journal,
                                     runtime=gate_module.runtime, live=True)
            require(item is not None and recovered[identifier] == item["request_path"],
                    "Check recovery does not bind the failed phase")
            paths += item["paths"]
        else:
            paths += module.validate(contract_path, value, repo, identifier, state_hash,
                                     workflow=facade, journal=journal, live=False)
    return paths


def pre_review_retry_proof(contract_path, value, repo, previous_path, binding, evidence_paths):
    return check_retry_proof(contract_path, value, repo, previous_path, binding, evidence_paths, kind="pre-review")


def gate_retry_proof(contract_path, value, repo, previous_path, binding, evidence_paths):
    return check_retry_proof(contract_path, value, repo, previous_path, binding, evidence_paths, kind="gates")


def slice_pre_review_retry_proof(contract_path, value, repo, slice_id, previous_path, binding, evidence_paths,
                                 integration_path=None):
    require(isinstance(binding, dict) and set(binding) == {"successful_phase", "retired_phases"}
            and isinstance(binding["successful_phase"], str), "Invalid slice check retry binding")
    state.relative_path(slice_id)
    state_hash = guarded_sha(previous_path, value)
    base = "auto-slice-pre-review-" + state_hash
    match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", binding["successful_phase"])
    require(match is not None and int(match.group(1)) <= value.get("autonomy", {}).get("technical_retries", 0),
            "Invalid successful slice check retry phase")
    output = Path(contract_path).parent / "pre-review" / repo / binding["successful_phase"]
    require(retry_evidence_location(contract_path, value, repo, state_hash, "pre_review_checks", "pre-review",
                                    output, evidence_paths),
            "Slice check evidence does not bind the successful retry")
    module = _load_internal("preflight_preintent_retry")
    journal = agent_implementation_proof_module.agent.operation_journal
    facade = SimpleNamespace(guard_path=guard_path, guarded_sha=guarded_sha, guarded_load=guarded_load,
                             read_policy=read_policy)
    found, paths = [], []
    for number in range(int(match.group(1))):
        identifier = base if number == 0 else base + "-retry-" + str(number)
        marker, *_ = module.paths(contract_path, identifier)
        guard_path(marker, value)
        if guarded_exists(marker, value):
            found.append(identifier)
            paths += module.validate(contract_path, value, repo, identifier, state_hash,
                                     workflow=facade, journal=journal, live=False, slice_id=slice_id)
            task_path = Path(contract_path).parent / "operations" / (identifier + "-gate-task.json")
            task = guarded_load(task_path, value)
            expected_integration = ((str(integration_path), guarded_sha(integration_path, value))
                                    if integration_path is not None else (None, None))
            require((task.get("integration_path"), task.get("integration_sha256")) == expected_integration,
                    "Slice check retry integration changed")
    require(found and binding["retired_phases"] == found, "Slice check retry history changed")
    return paths


def preflight(value, repo, path, initial, *, verify_autonomous_operation=True):
    result = guarded_load(absolute_file(path, value), value)
    bound(value, repo, result)
    require(result.get("status") in {"passed", "blocked"}, "Invalid preflight status")
    sealed = [path]
    if result["status"] == "passed":
        if value.get("workflow") == "fix" and value.get("acceptance", {}).get("mode") == "scenario-probe":
            sealed += _load_internal("autonomous_scenario_operation").validate_contract_selection(value)
        sealed += check_set(value, repo, "preflight_checks", result.get("evidence_paths"), initial)
        technical = value.get("autonomy", {}).get("technical_retries", 0)
        for evidence_path in result.get("evidence_paths", []):
            parent = Path(evidence_path).parent.name
            match = re.fullmatch(r"auto-preflight-[0-9a-f]{64}-retry-([1-9][0-9]*)", parent)
            if match and int(match.group(1)) > technical:
                require(result.get("recovery_retry") is not None, "Missing preflight recovery binding")
        retry = result.get("preintent_retry")
        if retry is not None:
            require(isinstance(retry, dict) and set(retry) == {"state_path", "state_sha256", "successful_phase", "retired_phases"},
                    "Invalid preflight retry binding")
            state_path = absolute_file(retry["state_path"], value)
            state_hash = guarded_sha(state_path, value)
            previous = guarded_load(state_path, value)
            require(state_hash == retry["state_sha256"] and isinstance(previous, dict)
                    and previous.get("status") == "initialized"
                    and state.same_source(manifest(value, repo, previous["source_manifest"]), initial,
                                          repo_read_excludes(value, repo)), "Preflight retry source changed")
            prefix = "auto-preflight-" + state_hash
            match = re.fullmatch(re.escape(prefix) + r"-retry-([1-9][0-9]*)", retry["successful_phase"])
            allowed = (value.get("autonomy", {}).get("technical_retries", 0)
                       + value.get("autonomy", {}).get("preflight_recovery_retries", 0))
            require(match is not None and int(match.group(1)) <= allowed,
                    "Invalid successful preflight retry phase")
            if int(match.group(1)) > technical:
                require(isinstance(result.get("recovery_retry"), dict), "Missing preflight recovery binding")
            module = _load_internal("preflight_preintent_retry")
            contract_path = value["_contract_path"]
            ids = []
            for number in range(int(match.group(1))):
                identifier = prefix if number == 0 else prefix + "-retry-" + str(number)
                marker, *_ = module.paths(contract_path, identifier)
                guard_path(marker, value)
                if guarded_exists(marker, value):
                    ids.append(identifier)
                    sealed += module.validate(contract_path, value, repo, identifier, state_hash,
                                              workflow=SimpleNamespace(guard_path=guard_path, guarded_sha=guarded_sha,
                                                                       guarded_load=guarded_load, read_policy=read_policy),
                                              journal=agent_implementation_proof_module.agent.operation_journal, live=False)
            require(ids and retry["retired_phases"] == ids, "Preflight retry history changed")
            sealed.append(str(state_path))
        recovery = result.get("recovery_retry")
        if recovery is not None:
            require(isinstance(recovery, dict) and set(recovery) == {"state_path", "state_sha256", "successful_phase", "count"},
                    "Invalid preflight recovery binding")
            state_path = absolute_file(recovery["state_path"], value)
            state_hash = guarded_sha(state_path, value)
            previous = guarded_load(state_path, value)
            require(state_hash == recovery["state_sha256"] and isinstance(previous, dict)
                    and previous.get("status") == "initialized"
                    and state.same_source(manifest(value, repo, previous["source_manifest"]), initial,
                                          repo_read_excludes(value, repo)), "Preflight recovery source changed")
            technical = value.get("autonomy", {}).get("technical_retries", 0)
            maximum = value.get("autonomy", {}).get("preflight_recovery_retries", 0)
            count = recovery["count"]
            require(type(count) is int and 1 <= count <= maximum, "Invalid preflight recovery count")
            successful = "auto-preflight-" + state_hash + "-retry-" + str(technical + count)
            require(recovery["successful_phase"] == successful, "Invalid successful preflight recovery phase")
            output = Path(value["_contract_path"]).parent / "preflight" / repo / successful
            require(all(Path(item).parent == output for item in result.get("evidence_paths", [])),
                    "Preflight evidence does not bind the successful recovery")
            module = _load_internal("preflight_recovery")
            facade = SimpleNamespace(guard_path=guard_path, guarded_sha=guarded_sha, guarded_exists=guarded_exists,
                                     guarded_load=guarded_load, read_policy=read_policy)
            journal = agent_implementation_proof_module.agent.operation_journal
            for number in range(1, count + 1):
                sealed += module.validate(value["_contract_path"], value, repo, state_path, state_hash, number,
                                          workflow=facade, journal=journal)
            sealed.append(str(state_path))
        autonomous_prerequisites = [item for item in value.get("prerequisites", [])
                                    if item["repo"] == repo
                                    and contract_rules.is_autonomous_prerequisite(item)]
        supplied = result.get("prerequisite_evidence_paths", {}) if autonomous_prerequisites else {}
        if autonomous_prerequisites:
            require(isinstance(supplied, dict) and set(supplied) == {item["id"] for item in autonomous_prerequisites},
                    "Autonomous prerequisite evidence does not match the contract")
        for item in value.get("prerequisites", []):
            if item["repo"] == repo:
                if contract_rules.is_autonomous_prerequisite(item):
                    evidence_path = supplied[item["id"]]
                    if item.get("kind") == "static":
                        sealed += _load_internal("static_check_proof").validate(value, repo, evidence_path, initial, item["id"])
                        continue
                    expected = check_paths.artifact(Path(path).parent, item["id"], "-record.json")
                    require(evidence_path == str(expected), "Autonomous prerequisite must bind this preflight attempt")
                else:
                    require(item["evidence_paths"], "Missing prerequisite evidence")
                    evidence_path = item["evidence_paths"][-1]
                sealed += proof(value, repo, evidence_path, initial,
                                item["id"], "orchestrator")
        if autonomous_prerequisites and verify_autonomous_operation:
            sealed += _load_internal("autonomous_gates").validate_prerequisite_operation(value, repo, path, result)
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
        agent_review_proof=agent_review_proof,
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


def agent_review_proof(value, repo, path, result, run_root, final):
    return agent_review_proof_module.validate(value, repo, path, result, run_root, final,
                                              access=agent_review_proof_access())


def agent_review_proof_access():
    access = agent_review_proof_module.ReviewProofAccess(
        absolute_file=absolute_file, agent_operation_seals=agent_operation_seals, guard_path=guard_path,
        event_manifest=event_manifest,
        guarded_load=guarded_load, guarded_sha=guarded_sha, history=history, require=require,
        repo_read_excludes=repo_read_excludes,
        require_independent_checker=require_independent_checker, state=state, timestamp=timestamp)
    return access


def audit_agent_review(contract_path, value, repo, slice_id, events, index):
    return agent_review_proof_module.audit_recorded(contract_path, value, repo, slice_id, events, index,
                                                     access=agent_review_proof_access())


def implementation_proof_access():
    return agent_implementation_proof_module.Access(
        agent_operation_seals=agent_operation_seals, event_manifest=event_manifest, gate_failure_proof=gate_failure_proof,
        gap_assessment_proof=gap_assessment_proof,
        guard_path=guard_path, in_scope=in_scope, guarded_load=guarded_load,
        guarded_resolve=guarded_resolve, guarded_sha=guarded_sha,
        repo_read_excludes=repo_read_excludes, require=require, state=state, timestamp=timestamp)


def gap_assessment_proof(contract_path, value, repo, path, result, previous_path, previous, final, *, live=True):
    audit_value = {**value, "_contract_path": str(contract_path)}
    return agent_assessment_proof_module.validate(audit_value, repo, path, result, previous_path, previous, final,
                                                  access=agent_review_proof_access(), live=live)


def implementation_proof(contract_path, value, repo, previous_path, previous, request, final, *, historical=False):
    _load_internal("static_check_proof").require_independent_author({**value, "_contract_path": str(contract_path)},
                                                                    request.get("original_agent_id"))
    return agent_implementation_proof_module.validate(contract_path, value, repo, previous_path, previous, request,
                                                       final, access=implementation_proof_access(), historical=historical)


def slice_implementation_proof(contract_path, value, repo, slice_id, request, base, final, *, slice_cache=None,
                               historical=False):
    _load_internal("static_check_proof").require_independent_author({**value, "_contract_path": str(contract_path)},
                                                                    request.get("author_agent_id"))
    access = SimpleNamespace(guarded_sha=guarded_sha, require=require, checked_slice_schedule=checked_slice_schedule,
        timestamp=timestamp, history=history, event_manifest=event_manifest, source_names=source_names, state=state,
        audit_slice_history=audit_slice_history, in_scope=in_scope, history_snapshot=history_snapshot,
        validate_history=validate_history, guard_path=guard_path, guarded_load=guarded_load,
        agent_operation_seals=agent_operation_seals, guarded_resolve=guarded_resolve, selected_slice=selected_slice,
        scope_input=scope_input, repo_read_excludes=repo_read_excludes, read_policy=read_policy,
        non_git_inventory=non_git_inventory, historical_gate_boundary_active=historical_gate_boundary_active,
        bound=bound, audit_autonomy_scope=audit_autonomy_scope, manifest=manifest,
        validate_slice_source_scope=validate_slice_source_scope, validate_git_slice_baselines=validate_git_slice_baselines)
    return agent_slice_implementation_proof_module.validate(contract_path, value, repo, slice_id, request, base, final,
                                                             workflow=access, slice_cache=slice_cache, historical=historical)


def audit_slice_implementation(contract_path, value, repo, slice_id, events, index, *, cache=None):
    event = events[index][2]
    if event.get("status") != "implemented":
        return
    if not (event.get("implementation_phase_id") is not None
            or value.get("telemetry_policy", {}).get("agent_slice_implementation_required")):
        return
    require(index == 0, "Slice author implementation must be the first state")
    base = manifest(value, repo, event.get("base_manifest"))
    final = event_manifest(value, repo, event)
    paths = slice_implementation_proof(contract_path, value, repo, slice_id, event, base, final, slice_cache=cache,
                                       historical=True)
    seals = event.get("artifact_hashes", {})
    require(all(seals.get(path) == guarded_sha(path, value) for path in paths),
            "Slice implementation evidence is not sealed")


def slice_repair_proof(contract_path, value, repo, slice_id, previous_path, previous, request, final, *, slice_cache=None):
    names = ("guarded_sha", "require", "bound", "finding_proof", "manifest", "checked_slice_schedule", "timestamp", "history", "event_manifest",
             "source_names", "state", "audit_slice_history", "in_scope", "history_snapshot", "validate_history",
             "guard_path", "guarded_load", "agent_operation_seals", "guarded_resolve", "selected_slice",
             "scope_input", "repo_read_excludes", "non_git_inventory", "historical_gate_boundary_active",
             "historical_gate_boundary", "validate_history_historical", "pending_slice_repo_recovery",
             "pending_slice_plan_gap", "verify_slice_repo_reservation_historical", "verify_slice_plan_gap_reservation_historical",
             "helper_contract_binding", "read_policy", "with_read_policy", "pending_slice_failed_check",
             "verify_failed_check_checkpoint", "verify_failed_check_reservation_historical")
    access = SimpleNamespace(**{name: globals()[name] for name in names})
    return agent_slice_repair_proof_module.validate(contract_path, value, repo, slice_id, previous_path, previous,
                                                     request, final, workflow=access, slice_cache=slice_cache)


def slice_repo_recovery_access():
    names = ("GateFixLineage", "VERSION", "agent_operation_seals", "audit_autonomy_scope", "audit_slice_history", "bound",
             "checked_slice_schedule", "contract", "finding_proof", "fresh", "guard_path", "guarded_exists",
             "guarded_load", "guarded_resolve", "guarded_sha", "helper_contract_binding", "historical_gate_boundary", "historical_slice_cache", "history",
             "history_snapshot", "in_scope", "manifest", "non_git_inventory", "prepare_run_artifact", "repo_handoffs",
             "repo_read_excludes", "read_policy", "require", "review_budget", "review_budget_status", "scope_input",
             "slice_capture_paths", "source_names", "state", "timestamp", "validate_history", "validate_history_historical",
             "validate_slice_source_scope", "validate_git_slice_baselines", "pending_slice_failed_check",
             "verify_failed_check_reservation_historical", "verify_failed_check_checkpoint", "with_read_policy")
    return SimpleNamespace(**{name: globals()[name] for name in names})


def verify_autonomous_integration_authorization(contract_path, repo, path, expected_sha):
    return slice_repo_repair_authorization_module.verify_historical(contract_path, repo, path, expected_sha,
                                                                      workflow=slice_repo_recovery_access())


def pending_slice_repo_recovery(contract_path, repo, *, inherited_policy=(), expected_sha256=None):
    value = contract(contract_path, inherited_policy=inherited_policy, expected_sha256=expected_sha256)
    if repo not in value.get("slice_schedules", {}):
        return None
    access = slice_repo_recovery_access()
    def bound_contract(path, **kwargs):
        nested_policy = kwargs.pop("inherited_policy", ())
        kwargs["inherited_policy"] = (*inherited_policy, *nested_policy)
        if Path(path) == Path(contract_path) and expected_sha256 is not None:
            nested_sha = kwargs.pop("expected_sha256", expected_sha256)
            require(nested_sha == expected_sha256, "Conflicting expected contract hash")
            kwargs["expected_sha256"] = expected_sha256
        return contract(path, **kwargs)
    access.contract = bound_contract
    def bound_slice_history(path, target_repo, slice_id, **kwargs):
        nested_policy = kwargs.pop("inherited_policy", ())
        kwargs["inherited_policy"] = (*inherited_policy, *nested_policy)
        if Path(path) == Path(contract_path) and expected_sha256 is not None:
            nested_sha = kwargs.pop("expected_sha256", expected_sha256)
            require(nested_sha == expected_sha256, "Conflicting expected contract hash")
            kwargs["expected_sha256"] = expected_sha256
        return audit_slice_history(path, target_repo, slice_id, **kwargs)
    access.audit_slice_history = bound_slice_history
    binding = {"contract_path": str(Path(contract_path).absolute()), "contract_sha256": expected_sha256,
               "inherited_policy": tuple(inherited_policy)}
    token = _nested_access_binding.set(binding)
    try:
        return slice_repo_repair_reservation_module.pending(contract_path, repo, workflow=access)
    finally:
        _nested_access_binding.reset(token)


def pending_slice_plan_gap(contract_path, repo):
    value = contract(contract_path)
    if repo not in value.get("slice_schedules", {}):
        return None
    access = slice_repo_recovery_access()
    for name in ("agent_assessment_proof", "historical_agent_assessment_proof", "criteria_for", "event_manifest", "fresh_non_git_inventory", "guarded_names"):
        setattr(access, name, globals()[name])
    return _load_internal("slice_plan_gap_reservation").pending(contract_path, repo, workflow=access)


def pending_slice_failed_check(contract_path, repo):
    value = contract(contract_path)
    if repo not in value.get("slice_schedules", {}):
        return None
    rows = history(Path(contract_path).parent / repo, value)
    if not any(row[2].get("slice_failed_check_reservation") is not None for row in rows):
        return None
    if rows[-1][2].get("status") in TERMINAL:
        return None
    require(not read_policy(value), "Failed-check reservation with read exclusions requires reconciliation")
    return _load_internal("slice_failed_check_reservation").pending(contract_path, repo)


def failed_check_boundary(contract_path, *, deadline=None):
    access = SimpleNamespace(contract=contract, guarded_resolve=guarded_resolve, guard_path=guard_path,
                             state=state, _load_internal=_load_internal)
    return _load_internal("failed_check_lock").hold(contract_path, workflow=access, deadline=deadline)


def slice_plan_gap_access():
    access = slice_repo_recovery_access()
    for name in ("_load_internal", "agent_assessment_proof", "historical_agent_assessment_proof", "check_seals", "criteria_for", "event_manifest", "fresh_non_git_inventory",
                 "gate_slice_histories", "guarded_names", "prepare_slice_gate", "recovery_reference"):
        setattr(access, name, globals()[name])
    return access


def verify_autonomous_plan_gap_authorization(contract_path, repo, path, expected_sha):
    return _load_internal("slice_plan_gap_authorization").verify_historical(contract_path, repo, path, expected_sha,
                                                                               workflow=slice_plan_gap_access())


def verify_slice_plan_gap_checkpoint(contract_path, repo, slice_id, path, expected_sha):
    return _load_internal("slice_plan_gap_checkpoint").verify_historical(contract_path, repo, slice_id, path, expected_sha,
                                                                          workflow=slice_plan_gap_access())


def slice_plan_gap_proof(contract_path, value, repo, slice_id, previous_path, previous, request, final, *, slice_cache=None,
                         details=None):
    return _load_internal("agent_slice_plan_gap_proof").validate(contract_path, value, repo, slice_id, previous_path, previous,
        request, final, workflow=slice_plan_gap_access(), slice_cache=slice_cache, details=details)


def verify_slice_plan_gap_edits(contract_path, value, repo, slice_id, previous_path, previous, request, final):
    details = {}
    bound_request = {**request, "at": request.get("at") or datetime.now(timezone.utc).isoformat()}
    seals = slice_plan_gap_proof(contract_path, value, repo, slice_id, previous_path, previous, bound_request, final,
                                  slice_cache=historical_slice_cache(), details=details)
    return details["allowed_paths"], seals


def verify_failed_check_authorization(contract_path, repo, path, expected_sha):
    return _load_internal("slice_failed_check_authorization").verify_historical(contract_path, repo, path, expected_sha)


def verify_failed_check_checkpoint(contract_path, repo, slice_id, path, expected_sha):
    return _load_internal("slice_failed_check_checkpoint").verify_historical(
        contract_path, repo, slice_id, path, expected_sha, workflow=slice_plan_gap_access())


def slice_failed_check_proof(contract_path, value, repo, slice_id, previous_path, previous, request, final, *,
                             slice_cache=None, details=None):
    return _load_internal("agent_slice_failed_check_proof").validate(
        contract_path, value, repo, slice_id, previous_path, previous, request, final,
        workflow=slice_plan_gap_access(), slice_cache=slice_cache, details=details)


def verify_failed_check_edits(contract_path, value, repo, slice_id, previous_path, previous, request, final):
    details = {}
    bound_request = {**request, "at": request.get("at") or datetime.now(timezone.utc).isoformat()}
    seals = slice_failed_check_proof(contract_path, value, repo, slice_id, previous_path, previous, bound_request, final,
                                     slice_cache=historical_slice_cache(), details=details)
    return details["allowed_paths"], seals


def slice_plan_gap_recovery(contract_path, value, repo, events, recovery_path, source_path, final,
                            historical_seals=None, *, verified=None):
    return _load_internal("slice_plan_gap_recovery").verify(contract_path, value, repo, events, recovery_path, source_path,
        final, historical_seals, verified=verified, workflow=slice_plan_gap_access())


def slice_failed_check_recovery(contract_path, value, repo, events, recovery_path, source_path, final,
                                historical_seals=None, *, verified=None):
    return _load_internal("slice_plan_gap_recovery").verify(contract_path, value, repo, events, recovery_path, source_path,
        final, historical_seals, verified=verified, workflow=slice_plan_gap_access(), failed_check=True)


def verify_slice_repo_reservation_historical(contract_path, repo, path, expected_sha, state_path):
    return slice_repo_repair_reservation_module.verify_historical(contract_path, repo, path, expected_sha, state_path,
                                                                   workflow=slice_repo_recovery_access())


def verify_slice_plan_gap_reservation_historical(contract_path, repo, path, expected_sha, state_path):
    value = contract(str(contract_path))
    rows = history(Path(contract_path).parent / repo, value)
    indexes = [index for index, row in enumerate(rows) if str(row[1]) == str(state_path)]
    require(len(indexes) == 1, "Plan-gap repair repository state is missing")
    result = _load_internal("slice_plan_gap_reservation").pending(contract_path, repo, workflow=slice_plan_gap_access(),
                                                                  events=rows[:indexes[0] + 1])
    require(result and result["path"] == str(path) and result["sha256"] == expected_sha,
            "Plan-gap repair reservation differs from its history")
    return result


def verify_failed_check_reservation_historical(contract_path, repo, path, expected_sha):
    return _load_internal("slice_failed_check_reservation").verify_historical(contract_path, repo, path, expected_sha)


def pending_slice_reservation_marker(contract_path, value, repo, events):
    """Detect an unconsumed reservation without dropping inherited read exclusions."""
    if not events or repo not in value.get("slice_schedules", {}):
        return False
    state.relative_path(repo)
    state_hash = guarded_sha(events[-1][1], value)
    root = guarded_resolve(Path(contract_path).absolute(), value).parent
    status = events[-1][2].get("status")
    if status == "needs-fix":
        marker = guard_path(root / repo / "review-reservations" / (state_hash + ".json"), value)
        return guarded_exists(marker, value)
    if status == "gates-passed":
        directory = guard_path(root / repo / "plan-gap-reservations", value)
        return guarded_exists(directory, value) and any(
            name.startswith(state_hash + "-") and name.endswith(".json") for name in guarded_names(directory, value))
    return False


def historical_gate_boundary_active():
    return slice_integration_matrix.historical_gate_boundary_active()


def historical_slice_cache():
    return slice_integration_matrix.historical_slice_cache()


def historical_gate_boundary(cache=None):
    return slice_integration_matrix.historical_gate_boundary(cache)


def slice_repo_repair_proof(contract_path, value, repo, slice_id, previous_path, previous, request, final, *, slice_cache=None,
                            details=None):
    return agent_slice_repo_repair_proof_module.validate(contract_path, value, repo, slice_id, previous_path, previous,
        request, final, workflow=slice_repo_recovery_access(), slice_cache=slice_cache, details=details)


def verify_autonomous_reconciliation(contract_path, value, repo, slice_id, checkpoint_path, checkpoint,
                                     previous_path, previous, request, final):
    """Authorize only reconciled paths proved by the original author's actual repair."""
    checkpoint_sha = guarded_sha(checkpoint_path, value)
    retry = _load_internal("slice_repo_repair_retry")
    attempt = retry.attempt_number(request.get("repair_phase_id"), checkpoint_sha)
    require(attempt > 0, "Integration reconciliation requires a recorded prior attempt")
    at = request.get("at") or datetime.now(timezone.utc).isoformat()
    bound_request = {**request, "at": at}
    details = {}
    seals = slice_repo_repair_proof(contract_path, value, repo, slice_id, previous_path, previous, bound_request, final,
                                    slice_cache=historical_slice_cache(), details=details)
    paths = details["reconciled"]
    require(paths, "Integration reconciliation has no verified paths")
    return paths, seals


def git_adoption_proof(contract_path, value, repo, path, scope, final):
    git = _load_internal("git_slice_inventory")
    record = guarded_load(path, value)
    require(isinstance(record, dict) and isinstance(record.get("task_path"), str)
            and isinstance(record.get("path"), str), "Invalid Git adoption evidence")
    require(source_names(value, repo).key(record["path"]) in source_names(value, repo).keys(scope),
            "Git adoption is outside repository scope")
    return git.verify_adoption(contract_path, value, repo, path, record["task_path"], final,
                               workflow=slice_repo_recovery_access())


def audit_slice_repair(contract_path, value, repo, slice_id, events, index, *, cache=None):
    event = events[index][2]
    if event.get("status") == "pre-review-passed" and event.get("action") == "dependency-recheck":
        require(index > 0 and events[index - 1][2].get("status") == "accepted" and event.get("integration_path"),
                "Dependency recheck lacks its accepted checkpoint")
        schedule, plan = checked_slice_schedule(value, repo, value["slice_schedules"][repo]["path"])
        items = {item["id"]: item for item in schedule["slices"]}
        cutoff = timestamp(event["at"])
        sibling_histories = {other: [row for row in history(Path(contract_path).parent / repo / "slices" / other, value)
                                     if timestamp(row[2]["at"]) <= cutoff]
                             for other in items if other != slice_id}
        _, paths, _ = integration_checkpoint(value, repo, contract_path, plan, items, slice_id, events[index - 1][2],
                                               events[:index], event, event_manifest(value, repo, event),
                                               sibling_histories=sibling_histories)
        seals = {str(guarded_resolve(Path(path), value)): digest
                 for path, digest in event.get("artifact_hashes", {}).items()}
        missing = [path for path in paths if seals.get(str(guarded_resolve(Path(path), value))) != guarded_sha(path, value)]
        require(not missing, "Dependency recheck checkpoint is not sealed: " + ", ".join(missing))
        return
    if event.get("status") == "edited-unverified" and event.get("action") == "integration-fix" and event.get("integration_path"):
        checkpoint = guarded_load(absolute_file(event["integration_path"], value), value)
        authorization = guarded_load(absolute_file(checkpoint.get("authorization_path"), value), value)
        if authorization.get("kind") == "autonomous-slice-repo-review-v1":
            require(index > 0 and value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True,
                    "Slice repo repair lacks autonomous author policy")
            previous_path, previous = events[index - 1][1:]
            paths = slice_repo_repair_proof(contract_path, value, repo, slice_id, previous_path, previous, event,
                                            event_manifest(value, repo, event), slice_cache=cache)
            seals = event.get("artifact_hashes", {})
            require(all(seals.get(path) == guarded_sha(path, value) for path in paths),
                    "Slice repo repair evidence is not sealed")
            return
        if authorization.get("kind") == "autonomous-slice-failed-check-v2":
            require(index > 0 and value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True,
                    "Slice failed-check repair lacks autonomous author policy")
            previous_path, previous = events[index - 1][1:]
            paths = slice_failed_check_proof(contract_path, value, repo, slice_id, previous_path, previous, event,
                                             event_manifest(value, repo, event), slice_cache=cache)
            seals = event.get("artifact_hashes", {})
            require(all(seals.get(path) == guarded_sha(path, value) for path in paths),
                    "Slice failed-check repair evidence is not sealed")
            return
    if (event.get("status") == "edited-unverified" and event.get("action") == "gate-fix"):
        require(index > 0 and value.get("autonomy") is not None
                and value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True,
                "Slice gate repair lacks autonomous author policy")
        previous_path, previous = events[index - 1][1:]
        require(previous.get("status") in {"implemented", "edited-unverified", "accepted"}, "Invalid slice gate repair predecessor")
        paths = slice_gate_repair_proof(contract_path, value, repo, slice_id, previous_path, previous, event,
                                        event_manifest(value, repo, event), slice_cache=cache)
        seals = event.get("artifact_hashes", {})
        require(all(seals.get(path) == guarded_sha(path, value) for path in paths),
                "Slice gate repair evidence is not sealed")
        return
    if (event.get("status") != "edited-unverified" or event.get("action") != "review-fix"
            or not value.get("telemetry_policy", {}).get("agent_slice_implementation_required")):
        return
    require(index > 0, "Slice repair is missing its review state")
    previous_path, previous = events[index - 1][1:]
    paths = slice_repair_proof(contract_path, value, repo, slice_id, previous_path, previous, event,
                               event_manifest(value, repo, event), slice_cache=cache)
    seals = event.get("artifact_hashes", {})
    require(all(seals.get(path) == guarded_sha(path, value) for path in paths),
            "Slice repair evidence is not sealed")


def slice_gate_repair_proof(contract_path, value, repo, slice_id, previous_path, previous, request, final, *, slice_cache=None):
    names = ("agent_operation_seals", "audit_slice_history", "capture_policy", "check_paths", "check_seals",
             "checked_slice_schedule", "event_manifest", "fresh", "guard_path", "guarded_exists", "guarded_load",
             "guarded_resolve", "guarded_sha", "helper_contract_binding", "history", "history_snapshot", "in_scope", "manifest", "non_git_inventory", "proof",
             "read_policy", "repo_handoffs", "repo_read_excludes", "require", "scope_input", "selected_slice",
             "slice_capture_paths", "source_names", "state", "timestamp", "validate_history", "historical_gate_boundary_active",
             "historical_gate_boundary", "validate_history_historical",
             "verify_slice_plan_gap_checkpoint", "verify_failed_check_checkpoint", "with_read_policy")
    access = SimpleNamespace(**{name: globals()[name] for name in names})
    return agent_slice_gate_proof_module.validate(contract_path, value, repo, slice_id, previous_path, previous,
        request, final, workflow=access, slice_cache=slice_cache)


def agent_repair_proof(contract_path, value, repo, previous_path, previous, request, final):
    return agent_repair_proof_module.validate(contract_path, value, repo, previous_path, previous, request,
                                               final, access=implementation_proof_access())


def agent_gate_repair_proof(contract_path, value, repo, previous_path, previous, request, final, *, historical=False):
    return agent_gate_repair_proof_module.validate(contract_path, value, repo, previous_path, previous, request,
                                                    final, access=implementation_proof_access(), historical=historical)


def audit_agent_repair(contract_path, value, repo, events, index):
    event = events[index][2]
    if event.get("status") != "edited-unverified" or event.get("action") != "review-fix":
        return
    if event.get("slice_repair_recovery_path"):
        require(value.get("slice_schedules", {}).get(repo) and
                (not value.get("telemetry_policy", {}).get("agent_repair_required")
                 or value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True),
                "Historical slice recovery lacks operation-bound authors")
        if value.get("telemetry_policy", {}).get("agent_repair_required"):
            path = event.get("slice_repo_reservation_path")
            require(index > 0 and isinstance(path, str) and event.get("artifact_hashes", {}).get(path) == guarded_sha(path, value),
                    "Historical slice recovery lacks its reserved repo pass")
            reserved = slice_repo_repair_reservation_module.verify_historical(contract_path, repo, path,
                guarded_sha(path, value), events[index - 1][1], workflow=slice_repo_recovery_access())
            recovery = guarded_load(event["slice_repair_recovery_path"], value)
            require(recovery.get("finding_slices") == reserved["authorization"]["finding_slices"],
                    "Historical slice recovery differs from its reserved findings")
        return
    if event.get("repair_task_path") is None:
        require(not value.get("telemetry_policy", {}).get("agent_repair_required"),
                "Historical review repair lacks its required agent operation")
        return
    require(index > 0, "Review repair is missing its preceding state")
    previous_path, previous = events[index - 1][1:]
    paths = agent_repair_proof(contract_path, value, repo, previous_path, previous, event,
                               event_manifest(value, repo, event))
    seals = event.get("artifact_hashes", {})
    require(all(seals.get(path) == guarded_sha(path, value) for path in paths),
            "Historical review repair operation is not sealed")


def audit_agent_gate_repair(contract_path, value, repo, events, index):
    event = events[index][2]
    action = event.get("action")
    if event.get("status") != "edited-unverified" or action not in {"gate-fix", "plan-gap"}:
        return
    if action == "plan-gap" and event.get("slice_plan_gap_recovery_path") is not None:
        require(index > 0 and value.get("telemetry_policy", {}).get("agent_plan_gap_required") is True
                and value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True,
                "Historical slice plan-gap lacks its bound repair policy")
        return
    if action == "gate-fix" and event.get("slice_failed_check_recovery_path") is not None:
        require(index > 0 and value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True,
                "Historical failed-check recovery lacks its bound slice author policy")
        # The repository history audit verifies the recovery and its sealed
        # slice-author operations after the common event checks.
        return
    field = "plan_gap_task_path" if action == "plan-gap" else "gate_repair_task_path"
    flag = "agent_plan_gap_required" if action == "plan-gap" else "agent_gate_repair_required"
    if event.get(field) is None:
        require(not value.get("telemetry_policy", {}).get(flag),
                "Historical repair lacks its required agent operation")
        return
    require(index > 0, "Gate repair is missing its preceding state")
    previous_path, previous = events[index - 1][1:]
    audit_value = {**value, "_contract_path": str(contract_path)}
    if action == "plan-gap" and value.get("workflow") == "fix" and "_fix_amendments" not in value:
        records = fix_amendment_records(contract_path, audit_value)
        effective = [record for record in records if timestamp(record["at"]) <= timestamp(previous["at"])]
        audit_value["_fix_amendments"] = effective
        audit_value["criteria"] = list(value["criteria"]) + [criterion for record in effective
                                                             for criterion in record["criteria"]]
    paths = agent_gate_repair_proof(contract_path, audit_value, repo, previous_path, previous, event,
                                    event_manifest(audit_value, repo, event), historical=True)
    seals = event.get("artifact_hashes", {})
    require(all(seals.get(path) == guarded_sha(path, value) for path in paths),
            "Historical gate repair operation is not sealed")


def slice_integration_proof(contract_path, value, repo, request):
    value = {**value, "_contract_path": str(contract_path)}
    require(value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True,
            "Sliced integration lacks operation-bound slice authors")
    names = ("run_local_path", "guarded_load", "bound", "check_seals", "checked_slice_schedule", "timestamp",
             "history", "guarded_sha", "audit_slice_history", "read_policy")
    access = SimpleNamespace(**{name: globals()[name] for name in names})
    expected, sealed = slice_integration_matrix.from_gate(contract_path, value, repo, request.get("slice_gate_path"),
                                                         request.get("at"), workflow=access)
    matrix_path = str(run_local_path(value, request.get("matrix_path"), file=True))
    require(guarded_load(matrix_path, value) == expected,
            "Slice integration matrix differs from the accepted slice contributions")
    gate = guarded_load(request["slice_gate_path"], value)
    authors = gate["slice_authors"]
    require(authors and request.get("original_agent_id") == authors[sorted(authors)[0]],
            "Slice integration original author differs from the accepted slice authors")
    return [matrix_path, *sealed]


def audit_agent_implementation(contract_path, value, repo, events, index):
    event = events[index][2]
    if event.get("status") != "implemented":
        return
    identifier = event.get("implementation_phase_id")
    if identifier is None:
        if (value.get("slice_schedules", {}).get(repo)
                and value.get("telemetry_policy", {}).get("agent_slice_implementation_required")):
            audit_value = value
            if value.get("workflow") == "fix":
                records = fix_amendment_records(contract_path, {**value, "_contract_path": str(contract_path)})
                effective = [record for record in records if timestamp(record["at"]) <= timestamp(event["at"])]
                amended_ids = {criterion["id"] for record in records for criterion in record["criteria"]}
                audit_value = {**value, "_fix_amendments": effective,
                               "criteria": [criterion for criterion in value["criteria"]
                                            if criterion["id"] not in amended_ids]
                                           + [criterion for record in effective for criterion in record["criteria"]]}
            paths = slice_integration_proof(contract_path, audit_value, repo, event)
            seals = event.get("artifact_hashes", {})
            require(all(seals.get(path) == guarded_sha(path, value) for path in paths),
                    "Historical slice integration is not sealed")
            return
        require(not value.get("telemetry_policy", {}).get("agent_implementation_required"),
                "Historical implementation lacks its required agent operation")
        return
    require(index > 0, "Implementation is missing its ready state")
    previous_path, previous = events[index - 1][1:]
    paths = implementation_proof(contract_path, value, repo, previous_path, previous, event,
                                 event_manifest(value, repo, event), historical=True)
    seals = event.get("artifact_hashes", {})
    require(all(seals.get(path) == guarded_sha(path, value) for path in paths),
            "Historical implementation operation is not sealed")


def assessment_access():
    return review_evaluation.AssessmentAccess(
        UNSPECIFIED_DELIVERY=UNSPECIFIED_DELIVERY,
        absolute_file=absolute_file,
        agent_assessment_proof=agent_assessment_proof,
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


def agent_assessment_proof(value, repo, path, result, final):
    identifier = result.get("agent_checker_phase_id")
    require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier), "Invalid checker phase ID")
    root = Path(value["_contract_path"]).parent
    start = guarded_load(absolute_file(root / "telemetry" / (identifier + "-start.json"), value), value)
    events = history(root / repo, value)
    previous_path = start.get("previous_state_path") if isinstance(start, dict) else None
    matches = [(index, candidate, record) for index, (_, candidate, record) in enumerate(events)
               if str(candidate) == previous_path]
    require(len(matches) == 1, "Checker predecessor is missing from history")
    index, previous, record = matches[0]
    require(index == len(events) - 1 or (index == len(events) - 2 and events[-1][2].get("status") == "verified"
            and events[-1][2].get("assessment_path") == str(path)), "Checker assessment is not current")
    return agent_assessment_proof_module.validate(value, repo, path, result, previous, record, final,
                                                 access=agent_review_proof_access())


def historical_agent_assessment_proof(value, repo, path, result, final, expected_previous):
    """Verify a checker against the exact earlier state explicitly sealed by a recovery."""
    identifier = result.get("agent_checker_phase_id")
    require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier), "Invalid checker phase ID")
    root = Path(value["_contract_path"]).parent
    start = guarded_load(absolute_file(root / "telemetry" / (identifier + "-start.json"), value), value)
    require(isinstance(start, dict) and start.get("previous_state_path") == str(expected_previous),
            "Historical checker predecessor differs from recovery")
    matches = [(candidate, record) for _, candidate, record in history(root / repo, value)
               if str(candidate) == str(expected_previous)]
    require(len(matches) == 1, "Historical checker predecessor is missing")
    previous, record = matches[0]
    return agent_assessment_proof_module.validate(value, repo, path, result, previous, record, final,
                                                   access=agent_review_proof_access(), live=False)


def agent_matrix_refresh_proof(contract_path, value, repo, previous_path, previous, matrix_path, identifier, final, *, event_at=None, live=True):
    access = SimpleNamespace(require=require, absolute_file=absolute_file, guarded_load=guarded_load, guarded_exists=guarded_exists,
                             guarded_sha=guarded_sha, timestamp=timestamp, repo_read_excludes=repo_read_excludes,
                             state=state, agent_operation_seals=agent_operation_seals, guard_path=guard_path)
    return agent_matrix_refresh_proof_module.validate(contract_path, value, repo, previous_path, previous,
                                                      matrix_path, identifier, final, workflow=access, event_at=event_at, live=live)


def audit_agent_matrix_refresh(contract_path, value, repo, events, index):
    event = events[index][2]
    identifier = event.get("matrix_refresh_phase_id")
    if event.get("status") != "pre-review-passed" or identifier is None:
        return
    require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier),
            "Invalid historical matrix refresh phase ID")
    require(index > 0, "Historical matrix refresh lacks its predecessor")
    previous_path, previous = events[index - 1][1:]
    if previous.get("matrix_refresh_phase_id") == identifier:
        return
    start_path = Path(contract_path).parent / "telemetry" / (identifier + "-start.json")
    start = guarded_load(absolute_file(start_path, value), value)
    records = fix_amendment_records(contract_path, {**value, "_contract_path": str(contract_path)})
    effective = [record for record in records if timestamp(record["at"]) <= timestamp(start["at"])]
    amended_ids = {criterion["id"] for record in records for criterion in record["criteria"]}
    historical = {**value, "_contract_path": str(contract_path), "_fix_amendments": effective,
                  "criteria": [criterion for criterion in value["criteria"] if criterion["id"] not in amended_ids]
                              + [criterion for record in effective for criterion in record["criteria"]]}
    paths = agent_matrix_refresh_proof(contract_path, historical, repo, previous_path, previous,
                                       event.get("matrix_path"), identifier, event_manifest(historical, repo, event),
                                       event_at=event["at"], live=False)
    seals = event.get("artifact_hashes", {})
    require(all(seals.get(path) == guarded_sha(path, historical) for path in paths),
            "Historical matrix refresh operation is not sealed")


def audit_agent_assessment(contract_path, value, repo, events, index):
    event = events[index][2]
    if event.get("status") != "verified":
        return
    path = event.get("assessment_path")
    result = guarded_load(absolute_file(path, value), value)
    identifier = result.get("agent_checker_phase_id") if isinstance(result, dict) else None
    if identifier is None:
        require(not value.get("telemetry_policy", {}).get("agent_checker_required"),
                "Historical assessment lacks its required checker operation")
        return
    require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier) and index > 0,
            "Historical checker assessment lacks a predecessor")
    start = guarded_load(absolute_file(Path(contract_path).parent / "telemetry" / (identifier + "-start.json"), value), value)
    matches = [(candidate, record) for _, candidate, record in events[:index]
               if str(candidate) == start.get("previous_state_path")]
    require(len(matches) == 1, "Historical checker predecessor is missing")
    previous_path, previous = matches[0]
    audit_value = {**value, "_contract_path": str(contract_path)}
    if value.get("workflow") == "fix" and "_fix_amendments" not in audit_value:
        audit_value["_fix_amendments"] = fix_amendment_records(contract_path, audit_value)
        audit_value["criteria"] = list(value["criteria"]) + [criterion
            for record in audit_value["_fix_amendments"] for criterion in record["criteria"]]
    paths = agent_assessment_proof_module.validate(audit_value, repo, path, result, previous_path, previous,
                                                    event_manifest(value, repo, event),
                                                    access=agent_review_proof_access(), live=False)
    seals = event.get("artifact_hashes", {})
    require(all(seals.get(item) == guarded_sha(item, value) for item in paths),
            "Historical checker operation is not sealed")


def slice_source_scope_record(contract_path, value, repo, descriptor):
    """Capture ignored files in approved slice scopes before any agent can edit them."""
    require(value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True,
            "Slice source scope requires bound slice authors")
    marker = Path(value["repo_paths"][repo]) / ".git"
    require(guarded_exists(marker, value), "Slice source scope requires a Git repository")
    schedule_path = value.get("slice_schedules", {}).get(repo, {}).get("path")
    schedule, plan = checked_slice_schedule(value, repo, schedule_path)
    patterns = [pattern for item in schedule["slices"] for pattern in item["write_scope"]]
    initial_scope = sorted(set(descriptor["scope"]) | set(descriptor["source_scope"]))
    policies = read_policy(value)
    read_excludes = repo_read_excludes(value, repo)
    base = state.capture(value["repo_paths"][repo], initial_scope, descriptor["excludes"], read_excludes, policies=policies)
    names = source_names(value, repo)
    paths = slice_capture_paths(value, repo, patterns)
    excludes = [*state.DEFAULT_EXCLUDES, *descriptor["excludes"]]
    existing = names.keys(base["files"])
    additions = sorted(path for path in paths if names.key(path) not in existing
                       and not names.intersects(path, excludes))
    scope = sorted(set(initial_scope) | set(additions))
    source = state.capture(value["repo_paths"][repo], scope, descriptor["excludes"], read_excludes, policies=policies)
    require(paths == slice_capture_paths(value, repo, patterns)
            and base == state.capture(value["repo_paths"][repo], initial_scope, descriptor["excludes"], read_excludes,
                                      policies=policies), "Slice source changed during initialization")
    return {"schema_version": 1, "run_id": value["run_id"], "repo": repo,
            "contract_sha256": guarded_sha(contract_path, value),
            "descriptor_sha256": state.digest(descriptor), "schedule_path": schedule_path,
            "schedule_sha256": plan["schedule_sha256"], "additions": additions, "source": source}


def validate_slice_source_scope(contract_path, value, repo, descriptor, path, source, *, current):
    require(value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True,
            "Slice source scope requires bound slice authors")
    expected = Path(contract_path).parent / "inputs" / ("slice-source-scope-" + state.digest(repo) + ".json")
    require(path == str(expected), "Invalid slice source scope path")
    record = guarded_load(absolute_file(path, value), value)
    schedule_path = value.get("slice_schedules", {}).get(repo, {}).get("path")
    schedule, plan = checked_slice_schedule(value, repo, schedule_path)
    additions = record.get("additions") if isinstance(record, dict) else None
    require(isinstance(additions, list) and all(isinstance(item, str) for item in additions)
            and additions == sorted(set(additions)), "Invalid slice source scope additions")
    patterns = [pattern for item in schedule["slices"] for pattern in item["write_scope"]]
    names = source_names(value, repo)
    require(all(in_scope(item, patterns, names) and not names.intersects(item, [*state.DEFAULT_EXCLUDES, *descriptor["excludes"]])
                for item in additions), "Slice source scope exceeds the approved schedule")
    require(set(record) == {"schema_version", "run_id", "repo", "contract_sha256", "descriptor_sha256",
                            "schedule_path", "schedule_sha256", "additions", "source"}
            and record["schema_version"] == 1 and record["run_id"] == value["run_id"] and record["repo"] == repo
            and record["contract_sha256"] == guarded_sha(contract_path, value)
            and record["descriptor_sha256"] == state.digest(descriptor)
            and record["schedule_path"] == schedule_path and record["schedule_sha256"] == plan["schedule_sha256"]
            and record["source"] == source, "Slice source scope differs from its initialized source")
    if current:
        require(record == slice_source_scope_record(contract_path, value, repo, descriptor),
                "Slice source scope changed before initialization")
    return sorted(set(descriptor["source_scope"]) | set(additions))


def validate_git_slice_baselines(contract_path, value, repo, descriptor, genesis_path, genesis_sha, path, expected_sha, *, current=False,
                                 verify_contents=True, verify_scope=None, deadline=None):
    names = ("state", "require", "in_scope", "guarded_resolve", "guarded_sha", "guarded_load", "guard_path",
             "checked_slice_schedule", "source_names", "read_policy", "validate_slice_source_scope", "slice_source_scope_record")
    access = SimpleNamespace(**{name: globals()[name] for name in names})
    return _load_internal("git_slice_baselines").validate(contract_path, value, repo, descriptor, genesis_path, genesis_sha,
        path, expected_sha, workflow=access, current=current, verify_contents=verify_contents, verify_scope=verify_scope,
        deadline=deadline)


def audit_autonomy_scope(contract_path, value, repo, events, index):
    event = events[index][2]
    if event.get("status") != "initialized":
        return
    path = event.get("autonomy_scope_descriptor_path")
    if path is None:
        require("autonomy_scope_descriptor_sha256" not in event, "Incomplete historical autonomous scope binding")
        return
    expected = Path(contract_path).parent / "inputs" / ("autonomy-scope-" + state.digest(repo) + ".json")
    require(index == 0 and value.get("autonomy") is not None and path == str(expected),
            "Invalid historical autonomous scope path")
    descriptor = guarded_load(absolute_file(path, value), value)
    autonomy_scope.validate(descriptor, value, repo, guarded_sha(contract_path, value), state=state, require=require)
    source_scope = descriptor["source_scope"]
    effective_excludes = descriptor["excludes"]
    extension = event.get("slice_source_scope_path")
    if extension is not None:
        source_scope = validate_slice_source_scope(contract_path, value, repo, descriptor, extension,
                                                   manifest(value, repo, event["initial_manifest"]), current=False)
        require(event.get("slice_source_scope_sha256") == guarded_sha(extension, value)
                and event.get("artifact_hashes", {}).get(extension) == guarded_sha(extension, value),
                "Historical slice source scope changed")
    else:
        require("slice_source_scope_sha256" not in event, "Incomplete slice source scope binding")
    baseline_path = event.get("git_slice_baselines_path")
    if baseline_path is not None:
        require(extension is not None and event.get("artifact_hashes", {}).get(baseline_path)
                == event.get("git_slice_baselines_sha256"), "Incomplete Git baseline binding")
        baseline = validate_git_slice_baselines(contract_path, value, repo, descriptor, extension,
            event["slice_source_scope_sha256"], baseline_path, event["git_slice_baselines_sha256"], verify_contents=False)
        require(baseline["baseline_dir"] == event.get("baseline_dir"), "Historical Git baseline directory changed")
    else:
        require("git_slice_baselines_sha256" not in event, "Incomplete Git baseline binding")
    git_inventory_path = event.get("git_worktree_inventory_path")
    if git_inventory_path is not None:
        require(not value.get("slice_schedules", {}).get(repo) and extension is None
                and event.get("artifact_hashes", {}).get(git_inventory_path) == event.get("git_worktree_inventory_sha256"),
                "Incomplete Git worktree inventory binding")
        git_inventory = validate_git_worktree_inventory(git_inventory_path, {**value, "_contract_path": str(contract_path)},
                                                        repo, verify_contents=False)
        require(git_inventory["inventory_sha256"] == event["git_worktree_inventory_sha256"]
                and git_inventory["baseline_dir"] == event.get("baseline_dir"), "Historical Git inventory changed")
        effective_excludes = sorted(set(descriptor["excludes"]) | set(git_inventory["reserved_excludes"]))
    else:
        require("git_worktree_inventory_sha256" not in event, "Incomplete Git worktree inventory binding")
    require(sorted(descriptor["scope"]) == sorted(event.get("scope", []))
            and sorted(source_scope) == sorted(event.get("source_scope", []))
            and sorted(effective_excludes) == sorted(event.get("excludes", []))
            and event.get("autonomy_scope_descriptor_sha256") == guarded_sha(path, value)
            and event.get("artifact_hashes", {}).get(path) == guarded_sha(path, value),
            "Historical autonomous scope binding changed")
    metadata_path = str(Path(contract_path).parent / "run.json")
    metadata = guarded_load(absolute_file(metadata_path, value), value)
    marker = metadata.get("autonomy_bootstrap_sha256") if isinstance(metadata, dict) else None
    if marker is not None:
        bootstrap_path = str(Path(contract_path).parent / "inputs/autonomy-bootstrap.json")
        require(event.get("autonomy_bootstrap_path") == bootstrap_path and event.get("autonomy_bootstrap_sha256") == marker,
                "Historical autonomous bootstrap binding is missing")
        bootstrap = guarded_load(absolute_file(bootstrap_path, value), value)
        autonomy_scope.validate_bootstrap(bootstrap, metadata, value, contract_path, repo, descriptor,
                                         guarded_sha(contract_path, value), state=state, require=require)
        require(all(event.get("artifact_hashes", {}).get(item) == guarded_sha(item, value)
                    for item in (bootstrap_path, metadata_path)), "Historical autonomous bootstrap binding changed")
    else:
        require("autonomy_bootstrap_path" not in event and "autonomy_bootstrap_sha256" not in event,
                "Unexpected historical autonomous bootstrap binding")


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


def review(value, repo, path, final, scope, prior_paths, run_root=None, evidence_seals=None, *, proof_source=None):
    return review_evaluation.review(value, repo, path, final, scope, prior_paths, run_root, evidence_seals,
                                    access=review_access(), proof_source=proof_source)


def assessment(value, repo, path, final, initial=None, *, delivery=None):
    paths = review_evaluation.assessment(value, repo, path, final, initial, delivery=delivery, access=assessment_access())
    if value.get("workflow") == "fix" and value.get("acceptance", {}).get("mode") == "scenario-probe":
        result = guarded_load(absolute_file(path, value), value)
        paths += _load_internal("autonomous_scenario_operation").validate_acceptance(value, repo, path, result, final)
    return paths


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
        pending_slice_reservation_marker=pending_slice_reservation_marker,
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
                                      pending_repo_recovery=pending_repo_recovery,
                                      pending_slice_reservation_marker=pending_slice_reservation_marker, history=history,
                                      validate_history=validate_history, require=require,
                                      digest=state.digest, snapshot=GateFixLineage.snapshot)


class GateFixLineage(gate_lineage.GateFixLineage):
    def __init__(self, value, repo, cache=None, *, allow_invalid_telemetry=False):
        limit = lifecycle_rules.authorized_limit(value, "gate_fix_limit", GATE_FIX_LIMIT)
        super().__init__(value, repo, cache, access=lineage_access(), limit=limit,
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
        require(not pending_slice_reservation_marker(source, value, repo, events),
                "Historical repo has an unsettled slice repair reservation")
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
    reservation = (index > 0 and event.get("status") == previous.get("status")
                   and (event.get("status") in {"ready", "gates-passed"} or
                        (event.get("status") in {"implemented", "edited-unverified", "reviewed", "reviewed-with-findings"}
                         and previous.get("slice_failed_check_reservation") is not None))
                   and event.get("slice_gate_reservation") is not None
                   and event.get("slice_gate_reservation") != previous.get("slice_gate_reservation"))
    failed_check_reservation = (index > 0 and event.get("status") == previous.get("status")
                   and event.get("status") in {"implemented", "edited-unverified", "reviewed", "reviewed-with-findings"}
                   and event.get("slice_failed_check_reservation") is not None
                   and event.get("slice_failed_check_reservation") != previous.get("slice_failed_check_reservation"))
    if failed_check_reservation:
        require(lineage.value.get("autonomy") is not None and not lineage.value.get("from_review")
                and lineage.value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True,
                "Failed-check reservation requires autonomous operation-bound slice authors")
        reference = event["slice_failed_check_reservation"]
        require(isinstance(reference, dict) and set(reference) == {"path", "sha256"},
                "Invalid failed-check reservation")
        require(not any(row[2].get("slice_failed_check_reservation", {}).get("path") == reference["path"]
                        for row in events[:index] if isinstance(row[2].get("slice_failed_check_reservation"), dict)),
                "Failed-check authorization was already reserved")
        allowed = {"sequence", "at", "gate_fix_count", "gate_fix_budget", "slice_failed_check_reservation",
                   "slice_failed_check_settlement_paths", "artifact_hashes"}
        require({key: value for key, value in event.items() if key not in allowed}
                == {key: value for key, value in previous.items() if key not in allowed},
                "Failed-check reservation changed repository state")
        effective_policy = read_policy(lineage.value)
        require(not effective_policy, "Failed-check authorization cannot yet audit inherited read exclusions")
        guard_path(Path(__file__).resolve().parent.parent / "lib" / "slice_failed_check_authorization.py", lineage.value)
        authorizer = _load_internal("slice_failed_check_authorization")
        auth = authorizer.verify_historical(
            contract_seal[0], lineage.repo, reference["path"], reference["sha256"],
            inherited_policy=effective_policy)
        previous_path = events[index - 1][1]
        require(auth["previous_state_path"] == str(previous_path)
                and auth["previous_state_sha256"] == guarded_sha(previous_path, lineage.value),
                "Failed-check reservation differs from its predecessor")
        proof = guarded_load(auth["attribution_path"], lineage.value)
        seals = event.get("artifact_hashes", {})
        # Early reservation events predate settlement seals and remain immutable.
        settlement = event.get("slice_failed_check_settlement_paths", [])
        require(isinstance(settlement, list) and all(isinstance(item, str) and item for item in settlement)
                and settlement == sorted(set(settlement)) and all(path in seals for path in settlement),
                "Failed-check reservation does not seal its settlement observations")
        require(seals.get(str(previous_path)) == auth["previous_state_sha256"]
                and seals.get(reference["path"]) == reference["sha256"]
                and seals.get(auth["attribution_path"]) == auth["attribution_sha256"]
                and all(seals.get(name) == digest for name, digest in proof["artifact_hashes"].items()),
                "Failed-check reservation does not seal its evidence")
        if auth.get("kind") == "autonomous-slice-failed-check-v2":
            boundary, intent = authorizer.publication_paths(Path(contract_seal[0]).parent / "operations", reference["path"])
            guard_path(boundary, lineage.value)
            guard_path(intent, lineage.value)
            require(seals.get(str(boundary)) == guarded_sha(boundary, lineage.value)
                    and seals.get(str(intent)) == guarded_sha(intent, lineage.value),
                    "Failed-check reservation does not seal publication evidence")
            for name in ("slice_failed_check_reservation", "operation_journal", "agent_operation"):
                guard_path(Path(__file__).resolve().parent.parent / "lib" / (name + ".py"), lineage.value)
            settlement_module = _load_internal("slice_failed_check_reservation")
            observed = settlement_module.require_settled_writers(
                Path(contract_seal[0]), lineage.value, lineage.repo, workflow=slice_plan_gap_access(),
                journal=_load_internal("operation_journal"), agent=_load_internal("agent_operation"),
                expected_hashes=dict(seals), as_of=timestamp(event["at"]))
            require(observed == settlement, "Failed-check reservation settlement differs from its history")
        require(timestamp(previous["at"]) <= timestamp(auth["at"]) <= timestamp(event["at"]),
                "Failed-check reservation predates its authorization")
        for slice_id, original in auth["starting_slices"].items():
            rows = history(Path(contract_seal[0]).parent / lineage.repo / "slices" / slice_id, lineage.value)
            prior_rows = [row for row in rows if timestamp(row[2]["at"]) <= timestamp(event["at"])]
            require(prior_rows and str(prior_rows[-1][1]) == original["state_path"]
                    and guarded_sha(prior_rows[-1][1], lineage.value) == original["state_sha256"],
                    "Failed-check reservation does not bind the current slice state")
            audited = audit_slice_history(contract_seal[0], lineage.repo, slice_id, strict=True,
                                          inherited_policy=read_policy(lineage.value),
                                          upto_state=original["state_path"])
            require(audited["state_sha256"] == original["state_sha256"],
                    "Failed-check reservation does not bind audited slice history")
    if reservation:
        require(lineage.value.get("autonomy") is not None and not lineage.value.get("from_review")
                and lineage.value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True,
                "Slice gate reservation requires autonomous operation-bound slice authors")
        reference = event["slice_gate_reservation"]
        require(isinstance(reference, dict) and set(reference) == {"path", "sha256", "slice_id", "slice_state_path", "slice_state_sha256"},
                "Invalid slice gate reservation")
        require(not any(row[2].get("slice_gate_reservation", {}).get("path") == reference["path"]
                        for row in events[:index] if isinstance(row[2].get("slice_gate_reservation"), dict)),
                "Slice gate failure was already reserved")
        allowed = {"sequence", "at", "gate_fix_count", "gate_fix_budget", "slice_gate_reservation", "artifact_hashes"}
        require({key: value for key, value in event.items() if key not in allowed}
                == {key: value for key, value in previous.items() if key not in allowed},
                "Slice gate reservation changed repository state")
        checks = _load_internal("autonomous_slice_checks")
        failure = _load_internal("slice_gate_failure")
        record = failure.verify_historical(contract_seal[0], lineage.value, lineage.repo, reference["slice_id"],
                 reference["path"], reference["sha256"], reference["slice_state_path"], workflow=checks.workflow, checks=checks)
        require(record["state_sha256"] == reference["slice_state_sha256"], "Slice gate reservation state differs")
        dependency = record.get("dependency_checkpoint")
        previous_slice = guarded_load(record["state_path"], lineage.value)
        integration_path = dependency["path"] if dependency else previous_slice.get("integration_path")
        checkpoint = guarded_load(integration_path, lineage.value) if integration_path else None
        failed_check = isinstance(checkpoint, dict) and checkpoint.get("kind") == "autonomous-slice-failed-check-checkpoint-v1"
        if failed_check:
            if not dependency:
                policies, _ = helper_contract_binding(contract_seal[0], read_policy(lineage.value),
                                                       lineage.value.get("_expected_contract_sha256"))
                require(not policies, "Failed-check gate repair requires unrestricted read policy")
                checkpoint_sha = previous_slice.get("artifact_hashes", {}).get(integration_path)
                require(isinstance(checkpoint_sha, str) and guarded_sha(integration_path, lineage.value) == checkpoint_sha,
                        "Slice gate predecessor does not seal its integration checkpoint")
                checkpoint = verify_failed_check_checkpoint(contract_seal[0], lineage.repo, reference["slice_id"],
                                                            integration_path, checkpoint_sha)
            reserved = [row for row in events[:index] if str(row[1]) == checkpoint["reservation_path"]]
            ref = previous.get("slice_failed_check_reservation")
            require(len(reserved) == 1 and isinstance(ref, dict)
                    and reserved[0][2].get("slice_failed_check_reservation") == ref
                    and guarded_sha(reserved[0][1], lineage.value) == checkpoint["reservation_sha256"]
                    and ref == {"path": checkpoint["authorization_path"], "sha256": checkpoint["authorization_sha256"]}
                    and not any(row[2].get("slice_failed_check_reservation") == ref
                                and row[2].get("slice_failed_check_recovery_path") for row in events[:index]),
                    "Slice gate reservation lacks current failed-check authority")
        elif event.get("status") not in {"ready", "gates-passed"}:
            require(False, "Slice gate reservation lacks current failed-check authority")
        elif event.get("status") == "gates-passed":
            gap = _load_internal("slice_plan_gap_reservation").pending(contract_seal[0], lineage.repo,
                                                                         workflow=slice_plan_gap_access(), events=events[:index])
            require(gap is not None and reference["slice_id"] in gap["authorization"]["execution_order"],
                    "Slice gate reservation lacks plan-gap authority")
        seals = event.get("artifact_hashes", {})
        require(seals.get(reference["path"]) == reference["sha256"]
                and all(seals.get(path) == digest for path, digest in record["artifact_hashes"].items()),
                "Slice gate reservation does not seal its failure")
        phase_end = guarded_load(Path(contract_seal[0]).parent / "telemetry" / (record["phase_id"] + "-end.json"), lineage.value)
        require(timestamp(previous["at"]) <= timestamp(phase_end["at"]) <= timestamp(event["at"]),
                "Slice gate reservation predates its failure")
        slice_events = history(Path(contract_seal[0]).parent / lineage.repo / "slices" / reference["slice_id"], lineage.value)
        at_reservation = [row for row in slice_events if timestamp(row[2]["at"]) <= timestamp(event["at"])]
        require(at_reservation and str(at_reservation[-1][1]) == reference["slice_state_path"]
                and guarded_sha(at_reservation[-1][1], lineage.value) == reference["slice_state_sha256"],
                "Slice gate reservation does not bind the current slice state")
        slice_audit = audit_slice_history(contract_seal[0], lineage.repo, reference["slice_id"], strict=True,
                                          upto_state=reference["slice_state_path"])
        require(slice_audit["state_path"] == reference["slice_state_path"]
                and slice_audit["state_sha256"] == reference["slice_state_sha256"],
                "Slice gate reservation does not bind audited slice history")
    repair = (event["status"] == "edited-unverified" and event.get("action") == "gate-fix"
              and not failed_check_reservation and not reservation
              and not event.get("slice_failed_check_recovery_path")
              and not event.get("fix_requirement_amendment_applied"))
    if repair:
        require(index > 0, "Gate fix needs a preceding lifecycle state")
        gate_failure_proof({**lineage.value, "_contract_path": str(contract_seal[0])}, lineage.repo,
                           event.get("gate_failure_path"), previous,
                           historical_seals=event.get("artifact_hashes", {}))
    current = event.get("gate_fix_count", 0)
    require(type(current) is int and current == previous.get("gate_fix_count", 0) + int(repair or reservation or failed_check_reservation),
            "Historical gate-fix counter is not derived from repair events")
    require(current <= lineage.limit, "Historical local gate-fix budget exceeded")
    budget = lineage.summary(current)
    if expect_budget or "gate_fix_budget" in event or "gate_fix_sources_sha256" in event:
        require(state.digest(event.get("gate_fix_budget")) == state.digest(budget)
                and event.get("gate_fix_sources_sha256") == lineage.source_hash(),
                "Historical gate-fix budget disagrees with audited history")
        require(not (repair or reservation or failed_check_reservation) or budget["cumulative_used_attempts"] <= lineage.limit,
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
        require(not pending_slice_reservation_marker(contract_path, historical_contract, repo, prior_events),
                "Historical repo has an unsettled slice repair reservation")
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
                        cache=None, upto_state=None, expected_sha256=None):
    inherited_policy, expected_sha256 = helper_contract_binding(contract_path, inherited_policy, expected_sha256)
    access = slice_history.SliceHistoryAccess(
        absolute_file=absolute_file,
        audit_agent_review=audit_agent_review,
        audit_slice_implementation=audit_slice_implementation,
        audit_slice_repair=audit_slice_repair,
        audit_static_preflight=audit_static_preflight,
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
        validate_autonomy=validate_autonomy,
        with_read_policy=with_read_policy)
    if cache is None:
        cache = historical_slice_cache()
        if cache is None:
            cache = {}
    with slice_integration_matrix.historical_cache_scope(cache):
        return slice_history.audit_slice_history(contract_path, repo, slice_id, inherited_policy=inherited_policy,
            visited_contracts=visited_contracts, strict=strict, cache=cache, upto_state=upto_state, expected_sha256=expected_sha256,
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
    limit = lifecycle_rules.authorized_limit(value, "review_fix_limit", REVIEW_FIX_BUDGET)
    return review_budget_rules.review_budget(events, contract_path, value, repo, visited_contracts,
                                              gate_lineage=gate_lineage, certificate=certificate, access=access,
                                              state=state, version=VERSION, standard_limit=limit)


def apply_budget_grant(contract_path, value, repo, request, events, previous, data, recovery_path=None, *,
                       gate_lineage=None):
    return budget_grants.apply_budget_grant(contract_path, value, repo, request, events, previous, data, recovery_path, gate_lineage=gate_lineage, access=apply_budget_grant_access())


def repair_phase_access():
    return repair_module.RepairPhaseAccess(
        VERSION=VERSION,
        absolute_file=absolute_file,
        agent_operation_seals=agent_operation_seals,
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


def transition(contract_path, repo, request_path, out, *, before_link=None, lock_deadline=None):
    options = {"deadline": lock_deadline} if lock_deadline is not None else {}
    with failed_check_boundary(contract_path, **options):
        return repo_transition_module.transition(contract_path, repo, request_path, out, access=repo_transition_access(),
                                                 before_link=before_link)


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
    with failed_check_boundary(contract_path):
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
        local_binding = record.get("local_input_binding")
        if not binding and not local_binding:
            continue
        if binding:
            manifest_path = checked_reference(value, binding["before"])
            observation = guarded_load(manifest_path, value)
            item = {"check_id": observation["check_id"], "evidence_path": path, "bindings": binding,
                    "inputs": observation["inputs"], "status": "verified"}
        else:
            item = {"check_id": record["criterion_id"], "evidence_path": path, "inputs": [], "status": "verified"}
        if local_binding:
            item["local_input_binding"] = local_binding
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


def validate_history(contract_path, repo, visited_contracts=None, read_excludes=(), *, inherited_policy=(), lineage_cache=None, lineage_out=None, verified_out=None, _candidate=None, _snapshot=None, expected_sha256=None):
    inherited_policy, expected_sha256 = helper_contract_binding(contract_path, inherited_policy, expected_sha256)
    return history_audit.validate_history(contract_path, repo, visited_contracts, read_excludes, inherited_policy=inherited_policy, lineage_cache=lineage_cache, lineage_out=lineage_out, verified_out=verified_out, _candidate=_candidate, _snapshot=_snapshot, expected_sha256=expected_sha256, access=history_audit_access())


def validate_history_historical(contract_path, repo, snapshot):
    """Replay a repo prefix using only slice versions available at its gates."""
    with slice_integration_matrix.historical_gate_boundary():
        return validate_history(contract_path, repo, _snapshot=snapshot)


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
        pending_slice_repo_recovery=pending_slice_repo_recovery,
        pending_slice_plan_gap=pending_slice_plan_gap,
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
    paths, author, recovery = repo_recovery_evidence.validate_repo_partial_retry(
        contract_path, value, repo, events, recovery_path, retry_id, final, applied_path,
        historical=historical, settled_at=settled_at, access=repo_recovery_evidence_access())
    end = guarded_load(Path(contract_path).parent / "telemetry" / f"{retry_id}-end.json", value)
    return paths + agent_operation_seals(contract_path, value, end), author, recovery


def review_fix_next(contract_path, repo, capsule_path=None, blocked_phase_id=None, retry_phase_id=None, *, failed_retry_phase_id=None):
    return repo_recovery.review_fix_next(contract_path, repo, capsule_path, blocked_phase_id, retry_phase_id, failed_retry_phase_id=failed_retry_phase_id, access=repo_recovery_access())


def validate_repo_handoff_consumption(value, repo, event, *, current=True):
    access = SimpleNamespace(absolute_file=absolute_file, checked_reference=checked_reference,
        deliverable_binding=deliverable_binding, event_manifest=event_manifest, fresh=fresh,
        guarded_load=guarded_load, guarded_sha=guarded_sha, guard_path=guard_path, history=history,
        proof=proof, require=require, timestamp=timestamp, validate_deliverables=validate_deliverables,
        validate_history=validate_history)
    return repo_handoffs.validate_consumption(value, repo, event, workflow=access,
        journal=agent_implementation_proof_module.agent.operation_journal, current=current)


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
        fresh_non_git_inventory=fresh_non_git_inventory,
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
        validate_repo_handoff_consumption=validate_repo_handoff_consumption,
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


def record_evidence(contract_path, repo, request_path, out, *, before_link=None):
    value = contract(contract_path)
    record = guarded_load(absolute_file(request_path, value), value)
    return record_evidence_record(contract_path, repo, record, out, before_link=before_link)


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


def record_evidence_record(contract_path, repo, record, out, *, before_link=None):
    return evidence_record.record_evidence_record(
        contract_path, repo, record, out, prepare_evidence_record=prepare_evidence_record, contract=contract,
        guarded_resolve=guarded_resolve, require=require, state=state, before_link=before_link)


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
                     tool_use_id=None, repair_recovery_path=None, recovery_phase_id=None, finding_id=None,
                     agent_operation_path=None, review_source_policy=None,
                     gate_reservation_state_path=None, gate_reservation_state_sha256=None,
                     integration_checkpoint_path=None, integration_checkpoint_sha256=None, checker_evidence_paths=None,
                     before_link=None, lock_deadline=None):
    record = {"phase_id": phase_id, "phase": phase, "event": event, "repo": repo,
              "at": at or datetime.now(timezone.utc).isoformat()}
    for key, value in (("status", status), ("end_reason", end_reason), ("agent_id", agent_id),
                       ("round", round), ("attempt", attempt), ("session_id", session_id), ("action", action),
                       ("previous_state_path", previous_state_path),
                       ("previous_state_sha256", previous_state_sha256),
                       ("gate_reservation_state_path", gate_reservation_state_path),
                       ("gate_reservation_state_sha256", gate_reservation_state_sha256),
                       ("integration_checkpoint_path", integration_checkpoint_path),
                       ("integration_checkpoint_sha256", integration_checkpoint_sha256),
                       ("checkpoint_path", checkpoint_path), ("capsule_path", capsule_path), ("slice_id", slice_id),
                       ("agent_operation_path", agent_operation_path),
                       ("review_source_policy", review_source_policy),
                       ("tool_use_id", tool_use_id), ("repair_recovery_path", repair_recovery_path),
                       ("recovery_phase_id", recovery_phase_id), ("finding_id", finding_id)):
        if value is not None:
            record[key] = value
    if gate_results is not None:
        record["gate_results"] = gate_results
    if checker_evidence_paths is not None:
        require(phase == "checker" and event == "phase-start", "Checker evidence is only valid at checker start")
        record["checker_evidence_paths"] = checker_evidence_paths
    return phase_from_record(contract_path, record, out, before_link=before_link, lock_deadline=lock_deadline)


def phase_from_record(contract_path, record, out, *, before_link=None, lock_deadline=None,
                      use_environment_session=True):
    access = phase_events.PhaseAccess(
        bound=bound,
        check_related_budgets=check_related_budgets,
        checked_slice_schedule=checked_slice_schedule,
        contract=contract,
        event_manifest=event_manifest,
        fresh=fresh,
        history=history,
        manifest=manifest,
        pending_repo_recovery=pending_repo_recovery,
        pending_slice_repo_recovery=pending_slice_repo_recovery,
        pending_slice_plan_gap=pending_slice_plan_gap,
        pending_slice_failed_check=pending_slice_failed_check,
        repo_retry_dependency_snapshots=repo_retry_dependency_snapshots,
        repo_retry_evidence_context=repo_retry_evidence_context,
        require_unreserved=require_unreserved,
        review_fix_next=review_fix_next,
        seal_files=seal_files,
        scope_input=scope_input,
        slice_capture_paths=slice_capture_paths,
        timestamp=timestamp,
        validate_history=validate_history,
        guarded_load=guarded_load,
        guarded_names=guarded_names,
        guarded_sha=guarded_sha,
        guarded_exists=guarded_exists)
    recorder = phase_events.PhaseRecorder(state, _artifact_access, slicer, VERSION, END_REASONS, access,
                                         agent_implementation_proof_module.agent.operation_journal, repo_handoffs,
                                         failed_check_boundary)
    return recorder.phase_from_record(contract_path, record, out, before_link=before_link, lock_deadline=lock_deadline,
                                      use_environment_session=use_environment_session)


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
        pending_slice_repo_recovery=pending_slice_repo_recovery,
        prior_lifecycle_event=prior_lifecycle_event,
        read_policy=read_policy,
        replacement_chain=replacement_chain,
        repo_read_excludes=repo_read_excludes,
        repo_recovery_reservation_status=repo_recovery_reservation_status,
        require=require,
        review_budget=review_budget,
        scope_amendment=scope_amendment,
        staged_deliverables=staged_deliverables,
        state=state,
        timestamp=timestamp,
        with_read_policy=with_read_policy,
    )


def digest(contract_path, repo, verbose=False, *, inherited_policy=(), expected_sha256=None):
    return digest_module.digest(contract_path, repo, verbose, access=digest_access(),
                                inherited_policy=inherited_policy, expected_sha256=expected_sha256)


def digest_all_repos(contract_path, verbose=False):
    return digest_module.digest_all_repos(contract_path, verbose, access=digest_access())
