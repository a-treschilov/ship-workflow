"""Validate the first author phase against a failed-check repair checkpoint.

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
    """Bind the original author's first attempt to the current reserved checkpoint."""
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
    workflow.require(path.is_absolute() and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
                     and record.get("phase_id") == "auto-slice-failed-check-" + digest,
                     "Invalid first failed-check author operation identity")
    checkpoint = load("slice_failed_check_checkpoint").verify_current(contract, repo, slice_id, path, digest)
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
