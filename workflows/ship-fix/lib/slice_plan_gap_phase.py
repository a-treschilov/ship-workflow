"""Validate the immutable start of an authorized slice plan-gap repair."""

from datetime import datetime, timezone
import importlib.util
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_plan_gap_phase_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def validate_start(contract_path, record, *, workflow):
    """Recheck checkpoint, original author and the exact operation at dispatch."""
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    workflow.require(value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True
                     and value.get("telemetry_policy", {}).get("agent_plan_gap_required") is True,
                     "Slice plan-gap phase requires operation-bound repair policy")
    repo, slice_id = record.get("repo"), record.get("slice_id")
    workflow.state.relative_path(repo)
    workflow.state.relative_path(slice_id)
    path = Path(record.get("integration_checkpoint_path", ""))
    digest = record.get("integration_checkpoint_sha256")
    workflow.require(path.is_absolute() and isinstance(digest, str), "Slice plan-gap checkpoint is missing")
    attempt = load("slice_plan_gap_retry").attempt_number(record.get("phase_id"), digest)
    if attempt:
        checkpoint = load("slice_plan_gap_checkpoint").verify_retry(contract, repo, slice_id, path, digest, attempt,
                                                                    record["at"], workflow=workflow)["checkpoint"]
    else:
        checkpoint = load("slice_plan_gap_checkpoint").verify_current(contract, repo, slice_id, path, digest,
                                                                        workflow=workflow)
    workflow.require(checkpoint["mode"] == "repair" and record.get("event") == "phase-start"
                     and record.get("phase") == "review-fix" and record.get("action") == "integration-fix"
                     and record.get("previous_state_path") == checkpoint["previous_state_path"]
                     and record.get("previous_state_sha256") == checkpoint["previous_state_sha256"]
                     and record.get("agent_id") == checkpoint["author_agent_id"],
                     "Slice plan-gap phase differs from its checkpoint")
    target = workflow.guarded_load(checkpoint["previous_state_path"], value)
    workflow.require(target.get("status") == "accepted" and record.get("round") == target.get("latest_review_round")
                     and workflow.timestamp(target["at"]) <= workflow.timestamp(checkpoint["at"])
                     <= workflow.timestamp(record["at"]) <= datetime.now(timezone.utc),
                     "Slice plan-gap phase has an invalid time or round")
    return {"path": str(path), "sha256": digest, "author_agent_id": checkpoint["author_agent_id"],
            "previous_state_path": checkpoint["previous_state_path"],
            "previous_state_sha256": checkpoint["previous_state_sha256"],
            "start_manifest": checkpoint["start_manifest"], "start_manifest_sha256": checkpoint["start_manifest_sha256"],
            "authorization_path": checkpoint["authorization_path"],
            "authorization_sha256": checkpoint["authorization_sha256"],
            "reservation_path": checkpoint["reservation_path"], "reservation_sha256": checkpoint["reservation_sha256"]}


def validate_active(contract_path, task_path, *, workflow):
    """Recheck an active author's prepared paths without treating unprepared edits as owned."""
    contract, task_path = Path(contract_path), Path(task_path)
    value = workflow.contract(str(contract))
    task = workflow.guarded_load(task_path, value)
    workflow.require(isinstance(task, dict) and isinstance(task.get("slice_author_phase_id"), str)
                     and isinstance(task.get("integration_checkpoint_path"), str)
                     and isinstance(task.get("integration_checkpoint_sha256"), str), "Invalid active plan-gap task")
    identifier, repo, slice_id = task["slice_author_phase_id"], task.get("repo"), task.get("slice_id")
    workflow.state.relative_path(repo)
    workflow.state.relative_path(slice_id)
    path = Path(task["integration_checkpoint_path"])
    digest = task["integration_checkpoint_sha256"]
    workflow.require(path.is_absolute() and workflow.guarded_sha(path, value) == digest, "Active plan-gap checkpoint changed")
    saved = workflow.guarded_load(path, value)
    auth = load("slice_plan_gap_authorization").verify_historical(contract, repo, saved["authorization_path"],
                                                                    saved["authorization_sha256"], workflow=workflow)
    expected_task = load("slice_plan_gap_dispatch").task_for(contract, value, repo, slice_id, identifier, path, digest,
                                                             auth, workflow=workflow)
    workflow.require(task_path == contract.parent / "tasks" / (identifier + ".json") and task == expected_task,
                     "Active plan-gap task differs from the original author scope")
    start_path = contract.parent / "telemetry" / (identifier + "-start.json")
    start = workflow.guarded_load(start_path, value)
    observation = {"path": str(path), "sha256": digest, "author_agent_id": saved["author_agent_id"],
                   "previous_state_path": saved["previous_state_path"], "previous_state_sha256": saved["previous_state_sha256"],
                   "start_manifest": saved["start_manifest"], "start_manifest_sha256": saved["start_manifest_sha256"],
                   "authorization_path": saved["authorization_path"], "authorization_sha256": saved["authorization_sha256"],
                   "reservation_path": saved["reservation_path"], "reservation_sha256": saved["reservation_sha256"]}
    target = workflow.guarded_load(saved["previous_state_path"], value)
    workflow.require(isinstance(start, dict) and start.get("event") == "phase-start" and start.get("phase_id") == identifier
                     and start.get("phase") == "review-fix" and start.get("action") == "integration-fix"
                     and start.get("run_id") == value["run_id"] and start.get("workflow") == value["workflow"]
                     and start.get("repo") == repo and start.get("slice_id") == slice_id
                     and start.get("agent_id") == saved["author_agent_id"]
                     and target.get("status") == "accepted" and start.get("round") == target.get("latest_review_round")
                     and workflow.timestamp(target["at"]) <= workflow.timestamp(saved["at"])
                     <= workflow.timestamp(start["at"]) <= datetime.now(timezone.utc)
                     and start.get("previous_state_path") == saved["previous_state_path"]
                     and start.get("previous_state_sha256") == saved["previous_state_sha256"]
                     and start.get("integration_checkpoint_path") == str(path)
                     and start.get("integration_checkpoint_sha256") == digest
                     and start.get("slice_integration_source") == observation,
                     "Active plan-gap task has no matching author phase")
    attempt = load("slice_plan_gap_retry").attempt_number(identifier, digest)
    unresolved = []
    if attempt:
        chain = load("slice_plan_gap_retry").validate_chain(contract, value, repo, slice_id, path, digest, saved,
                                                              attempt, start["at"], workflow=workflow)
        names = workflow.source_names(value, repo)
        unresolved = sorted(names.keys(chain["reconciled"]) - names.keys(chain["recognized"]))
    policies = workflow.read_policy(value)
    root = workflow.guarded_resolve(Path(task["repo_path"]).absolute(), value)
    scope = workflow.guarded_resolve(Path(task["touched"]).absolute(), value)
    baseline = workflow.guarded_resolve(Path(task["baseline_dir"]).absolute(), value)
    journal = workflow.state.touched_scope.read(workflow.state, scope, repo, root, baseline, policies)
    prepared = sorted(journal["prepared"]) if journal else []
    if journal:
        workflow.state.touched_scope.observations(workflow.state, journal, root, baseline, policies)
    unregistered = load("slice_plan_gap_pending").observe(contract, value, repo, slice_id, identifier,
                                                            start, task, auth, prepared, workflow=workflow)
    expected = load("slice_plan_gap_checkpoint").derive(contract, repo, saved["authorization_path"],
        saved["authorization_sha256"], slice_id, saved["start_manifest"], workflow=workflow,
        pending_paths=sorted(set(prepared) | set(unregistered) | set(unresolved)))
    expected["at"] = saved["at"]
    workflow.require(saved == expected, "Active plan-gap checkpoint differs from its authority")
    return {"checkpoint": saved, "authorization": auth, "prepared": prepared, "unregistered": unregistered,
            "unresolved": unresolved}


def validate_end(contract_path, record, *, workflow):
    """Close only a phase whose task and prepared source still match its start."""
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    identifier = record.get("phase_id")
    workflow.require(isinstance(identifier, str) and identifier, "Slice plan-gap phase is missing")
    task_path = contract.parent / "tasks" / (identifier + ".json")
    active = validate_active(contract, task_path, workflow=workflow)
    checkpoint = active["checkpoint"]
    workflow.require(record.get("status") != "passed" or not active["unregistered"],
                     "A successful plan-gap phase cannot contain unregistered edits")
    start_path = contract.parent / "telemetry" / (identifier + "-start.json")
    start = workflow.guarded_load(start_path, value)
    fields = ("run_id", "workflow", "repo", "slice_id", "phase_id", "phase", "action", "round",
              "previous_state_path", "previous_state_sha256", "integration_checkpoint_path", "integration_checkpoint_sha256")
    workflow.require(record.get("event") == "phase-end" and all(record.get(key) == start.get(key) for key in fields)
                     and record.get("start_sha256") == workflow.guarded_sha(start_path, value)
                     and (record.get("agent_id") == checkpoint["author_agent_id"]
                          or record.get("status") != "passed" and record.get("agent_id") is None)
                     and workflow.timestamp(start["at"]) <= workflow.timestamp(record["at"]) <= datetime.now(timezone.utc),
                     "Slice plan-gap phase end differs from its start")
    if active["unregistered"]:
        load("slice_plan_gap_reconciliation").verify_partial(contract, value, record["repo"], record["slice_id"],
                                                               identifier, record, active["unregistered"], workflow=workflow)
    return start["slice_integration_source"]
