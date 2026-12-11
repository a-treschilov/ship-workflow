"""Validate phase boundaries for an authorized slice integration repair."""

import importlib.util
from datetime import datetime, timezone
from pathlib import Path


spec = importlib.util.spec_from_file_location("ship_slice_repo_repair_phase_checkpoint",
                                              Path(__file__).with_name("slice_repo_repair_checkpoint.py"))
checkpoint = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checkpoint)
spec = importlib.util.spec_from_file_location("ship_slice_repo_repair_phase_reservation",
                                              Path(__file__).with_name("slice_repo_repair_reservation.py"))
reservation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reservation)
spec = importlib.util.spec_from_file_location("ship_slice_repo_repair_phase_retry",
                                              Path(__file__).with_name("slice_repo_repair_retry.py"))
retry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retry)


def validate(contract_path, record, *, workflow, pending_edits=False, allow_unknown_author=False, details=None):
    """Re-derive a boundary's authorization, source and original author."""
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    workflow.require(value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True,
                     "Integration repair requires an operation-bound slice author")
    repo, slice_id = record.get("repo"), record.get("slice_id")
    workflow.state.relative_path(repo)
    workflow.state.relative_path(slice_id)
    path = Path(record.get("integration_checkpoint_path", ""))
    expected_hash = record.get("integration_checkpoint_sha256")
    workflow.require(path.is_absolute() and isinstance(expected_hash, str), "Integration checkpoint reference is missing")
    workflow.guard_path(path, value)
    workflow.require(workflow.guarded_sha(path, value) == expected_hash, "Integration checkpoint changed")
    saved = workflow.guarded_load(path, value)
    workflow.require(isinstance(saved, dict) and isinstance(saved.get("authorization_path"), str)
                     and isinstance(saved.get("authorization_sha256"), str)
                     and isinstance(saved.get("start_manifest"), str), "Invalid integration checkpoint")
    attempt = retry.attempt_number(record.get("phase_id"), expected_hash)
    workflow.require(attempt <= value["autonomy"]["technical_retries"] + value["autonomy"].get("scope_reconciliation_retries", 0),
                     "Slice repo repair retry budget exceeded")
    reserved = reservation.pending(contract, repo, workflow=workflow)
    workflow.require(reserved and reserved["record"]["authorization_path"] == saved["authorization_path"]
                     and reserved["record"]["authorization_sha256"] == saved["authorization_sha256"],
                     "Integration phase requires its reserved repo pass")
    auth = checkpoint.authorization.verify_historical(contract, repo, saved["authorization_path"],
                                                       saved["authorization_sha256"], workflow=workflow)
    directory = (workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "review-checkpoints" /
                 auth["previous_state_sha256"])
    workflow.require(workflow.guarded_resolve(path, value) == directory / (slice_id + ".json"),
                     "Invalid integration checkpoint location")
    retry_details = {}
    _, last_source = retry.validate_chain(contract, value, repo, slice_id, path, expected_hash, saved, attempt,
                                          record["at"], workflow=workflow, details=retry_details)
    pending_paths = list(retry_details["reconciled"])
    repo_events = workflow.history(contract.parent / repo, value)
    git_genesis = (repo_events and repo_events[0][2].get("non_git_inventory_path") is None
                   and repo_events[0][2].get("slice_source_scope_path") is not None)
    if pending_edits and git_genesis:
        source = Path(__file__).with_name("git_slice_pending.py")
        spec = importlib.util.spec_from_file_location("ship_git_pending_phase", source)
        git_pending = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(git_pending)
        pending_paths += git_pending.current_report(contract, value, repo, slice_id, record, auth, workflow=workflow)
    expected = checkpoint.derive(contract, repo, saved["authorization_path"], saved["authorization_sha256"], slice_id,
        saved["start_manifest"], workflow=workflow, allow_pending_edits=pending_edits or attempt > 0,
        pending_paths=pending_paths)
    expected["at"] = saved.get("at")
    workflow.require(saved == expected and saved["mode"] == "repair", "Integration checkpoint differs from authorization")
    if details is not None:
        details.update(retry_details)
    if not pending_edits:
        previous = workflow.guarded_load(saved["previous_state_path"], value)
        current = workflow.state.capture(value["repo_paths"][repo], sorted(last_source["files"]), previous.get("excludes", []),
                                         workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
        workflow.require(workflow.state.same_source(last_source, current, workflow.repo_read_excludes(value, repo)),
                         "Integration retry source changed after its recorded boundary")
        if retry_details["expected_states"]:
            repo_events = workflow.history(contract.parent / repo, value)
            if repo_events[0][2].get("non_git_inventory_path") is not None:
                inventory = workflow.capture_non_git_inventory(value, repo)
            else:
                inventory = retry.git_inventory.capture(value, repo, workflow=workflow)
            retry.reconciliation.match_expected(inventory, retry_details["expected_states"],
                                                workflow.source_names(value, repo), workflow=workflow)
    workflow.require(record.get("phase") == "review-fix" and record.get("action") == "integration-fix"
                     and record.get("previous_state_path") == saved["previous_state_path"]
                     and record.get("previous_state_sha256") == saved["previous_state_sha256"]
                     and (record.get("agent_id") == saved["author_agent_id"]
                          or allow_unknown_author and record.get("agent_id") is None),
                     "Integration repair phase differs from its checkpoint")
    target = workflow.guarded_load(saved["previous_state_path"], value)
    workflow.require(target.get("status") == "accepted" and record.get("round") == target.get("latest_review_round")
                     and workflow.timestamp(target["at"]) <= workflow.timestamp(saved["at"])
                     <= workflow.timestamp(record["at"]) <= datetime.now(timezone.utc),
                     "Integration repair phase has an invalid time or round")
    return {"path": str(path), "sha256": expected_hash, "author_agent_id": saved["author_agent_id"],
            "previous_state_path": saved["previous_state_path"],
            "previous_state_sha256": saved["previous_state_sha256"],
            "start_manifest": saved["start_manifest"], "start_manifest_sha256": saved["start_manifest_sha256"],
            "authorization_path": saved["authorization_path"], "authorization_sha256": saved["authorization_sha256"],
            "reservation_path": reserved["path"], "reservation_sha256": reserved["sha256"]}
