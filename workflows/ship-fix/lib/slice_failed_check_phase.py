"""Validate an author phase against a failed-check repair checkpoint.

This validates an authorization only. It does not publish or dispatch an operation.
"""

from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import re


def load(name):
    spec = importlib.util.spec_from_file_location("ship_failed_check_phase_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def validate_start(contract_path, record, *, workflow):
    """Bind the original author and any confirmed pre-intent retries to the checkpoint."""
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    policy = value.get("telemetry_policy", {})
    workflow.require(policy.get("agent_slice_implementation_required") is True,
                     "Failed-check repair requires the operation-bound original author")
    repo, slice_id = record.get("repo"), record.get("slice_id")
    workflow.state.relative_path(repo)
    workflow.state.relative_path(slice_id)
    path = Path(record.get("integration_checkpoint_path", ""))
    digest = record.get("integration_checkpoint_sha256")
    workflow.require(path.is_absolute() and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest),
                     "Invalid failed-check author checkpoint")
    retry = load("slice_failed_check_retry")
    attempt = retry.attempt_number(record.get("phase_id"), digest)
    checkpoint = load("slice_failed_check_checkpoint").verify_current(contract, repo, slice_id, path, digest)
    retry.validate_prior(contract, value, repo, slice_id, path, digest, checkpoint, attempt, workflow=workflow,
                         journal=load("operation_journal"), agent=load("agent_operation"))
    previous = workflow.guarded_load(checkpoint["previous_state_path"], value)
    workflow.require(checkpoint.get("mode") == "repair" and record.get("event") == "phase-start"
                     and record.get("phase") == "review-fix" and record.get("action") == "integration-fix"
                     and record.get("run_id") == value["run_id"] and record.get("workflow") == value["workflow"]
                     and record.get("previous_state_path") == checkpoint["previous_state_path"]
                     and record.get("previous_state_sha256") == checkpoint["previous_state_sha256"]
                     and record.get("agent_id") == checkpoint["author_agent_id"]
                     and previous.get("status") == "accepted" and record.get("round") == previous.get("latest_review_round")
                     and workflow.timestamp(previous["at"]) <= workflow.timestamp(checkpoint["at"])
                     <= workflow.timestamp(record["at"]) <= datetime.now(timezone.utc),
                     "Failed-check author phase differs from its checkpoint")
    task_path = contract.parent / "tasks" / (record["phase_id"] + ".json")
    workflow.guard_path(task_path, value)
    auth = load("slice_failed_check_authorization").verify_historical(
        contract, repo, checkpoint["authorization_path"], checkpoint["authorization_sha256"])
    expected_task = load("slice_failed_check_dispatch").task_for(
        contract, value, repo, slice_id, record["phase_id"], path, digest, auth, workflow=workflow)
    workflow.require(workflow.guarded_load(task_path, value) == expected_task,
                     "Failed-check author phase has a different scoped task")
    return {"path": str(path), "sha256": digest, "author_agent_id": checkpoint["author_agent_id"],
            "previous_state_path": checkpoint["previous_state_path"],
            "previous_state_sha256": checkpoint["previous_state_sha256"],
            "start_manifest": checkpoint["start_manifest"], "start_manifest_sha256": checkpoint["start_manifest_sha256"],
            "authorization_path": checkpoint["authorization_path"],
            "authorization_sha256": checkpoint["authorization_sha256"],
            "reservation_path": checkpoint["reservation_path"], "reservation_sha256": checkpoint["reservation_sha256"]}


def validate_active(contract_path, task_path, *, workflow):
    """Recheck an author task against the reserved check and its original phase."""
    contract, task_path = Path(contract_path), Path(task_path)
    value = workflow.contract(str(contract))
    task = workflow.guarded_load(task_path, value)
    workflow.require(isinstance(task, dict) and isinstance(task.get("slice_author_phase_id"), str)
                     and isinstance(task.get("integration_checkpoint_path"), str)
                     and isinstance(task.get("integration_checkpoint_sha256"), str),
                     "Invalid active failed-check task")
    identifier, repo, slice_id = task["slice_author_phase_id"], task.get("repo"), task.get("slice_id")
    path, digest = Path(task["integration_checkpoint_path"]), task["integration_checkpoint_sha256"]
    checkpoint = load("slice_failed_check_checkpoint").verify_historical(
        contract, repo, slice_id, path, digest, workflow=workflow)
    reserved = load("slice_failed_check_reservation").pending(contract, repo)
    workflow.require(reserved is not None and reserved["path"] == checkpoint["reservation_path"]
                     and reserved["sha256"] == checkpoint["reservation_sha256"],
                     "Failed-check reservation is not current")
    auth = reserved["authorization"]
    expected = load("slice_failed_check_dispatch").task_for(contract, value, repo, slice_id, identifier,
                                                               path, digest, auth, workflow=workflow)
    workflow.require(task_path == contract.parent / "tasks" / (identifier + ".json") and task == expected,
                     "Active failed-check task differs from the original author scope")
    start_path = contract.parent / "telemetry" / (identifier + "-start.json")
    start = workflow.guarded_load(start_path, value)
    source = {"path": str(path), "sha256": digest, "author_agent_id": checkpoint["author_agent_id"],
              "previous_state_path": checkpoint["previous_state_path"],
              "previous_state_sha256": checkpoint["previous_state_sha256"],
              "start_manifest": checkpoint["start_manifest"], "start_manifest_sha256": checkpoint["start_manifest_sha256"],
              "authorization_path": checkpoint["authorization_path"], "authorization_sha256": checkpoint["authorization_sha256"],
              "reservation_path": checkpoint["reservation_path"], "reservation_sha256": checkpoint["reservation_sha256"]}
    previous = workflow.guarded_load(checkpoint["previous_state_path"], value)
    workflow.require(isinstance(start, dict) and start.get("event") == "phase-start"
                     and start.get("phase_id") == identifier and start.get("phase") == "review-fix"
                     and start.get("action") == "integration-fix" and start.get("repo") == repo
                     and start.get("slice_id") == slice_id and start.get("run_id") == value["run_id"]
                     and start.get("workflow") == value["workflow"] and start.get("agent_id") == checkpoint["author_agent_id"]
                     and start.get("round") == previous.get("latest_review_round")
                     and start.get("previous_state_path") == checkpoint["previous_state_path"]
                     and start.get("previous_state_sha256") == checkpoint["previous_state_sha256"]
                     and start.get("integration_checkpoint_path") == str(path)
                     and start.get("integration_checkpoint_sha256") == digest
                     and start.get("slice_integration_source") == source
                     and workflow.timestamp(previous["at"]) <= workflow.timestamp(checkpoint["at"])
                     <= workflow.timestamp(start["at"]) <= datetime.now(timezone.utc),
                     "Active failed-check task has no matching author phase")
    policies = workflow.read_policy(value)
    root = workflow.guarded_resolve(Path(task["repo_path"]).absolute(), value)
    scope = workflow.guarded_resolve(Path(task["touched"]).absolute(), value)
    baseline = workflow.guarded_resolve(Path(task["baseline_dir"]).absolute(), value)
    touched = workflow.state.touched_scope.read(workflow.state, scope, repo, root, baseline, policies)
    prepared = sorted(touched["prepared"]) if touched else []
    if touched:
        workflow.state.touched_scope.observations(workflow.state, touched, root, baseline, policies)
    unregistered = load("slice_plan_gap_pending").observe(contract, value, repo, slice_id, identifier,
                                                            start, task, auth, prepared, workflow=workflow)
    return {"checkpoint": checkpoint, "authorization": auth, "prepared": prepared, "unregistered": unregistered}


def validate_end(contract_path, record, *, workflow):
    """Bind a completed author phase to its original task and observed source."""
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    identifier = record.get("phase_id")
    workflow.require(isinstance(identifier, str) and identifier, "Failed-check author phase is missing")
    task_path = contract.parent / "tasks" / (identifier + ".json")
    active = validate_active(contract, task_path, workflow=workflow)
    checkpoint = active["checkpoint"]
    workflow.require(record.get("status") != "passed" or not active["unregistered"],
                     "A successful failed-check phase cannot contain unregistered edits")
    start_path = contract.parent / "telemetry" / (identifier + "-start.json")
    start = workflow.guarded_load(start_path, value)
    fields = ("run_id", "workflow", "repo", "slice_id", "phase_id", "phase", "action", "round",
              "previous_state_path", "previous_state_sha256", "integration_checkpoint_path", "integration_checkpoint_sha256")
    workflow.require(record.get("event") == "phase-end" and all(record.get(key) == start.get(key) for key in fields)
                     and record.get("start_sha256") == workflow.guarded_sha(start_path, value)
                     and (record.get("agent_id") == checkpoint["author_agent_id"]
                          or record.get("status") != "passed" and record.get("agent_id") is None)
                     and workflow.timestamp(start["at"]) <= workflow.timestamp(record["at"]) <= datetime.now(timezone.utc),
                     "Failed-check author phase end differs from its start")
    return start["slice_integration_source"]
