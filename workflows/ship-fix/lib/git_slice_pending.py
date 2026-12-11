"""Observe an in-flight Git author without certifying its unregistered work."""

import importlib.util
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_git_pending_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agent = load("agent_operation")
inventory = load("git_slice_inventory")
scope = load("slice_repo_scope_reconciliation")


def observe(contract_path, value, repo, slice_id, phase_id, auth, *, workflow, prior_paths=()):
    """Only permit rejoining an actual operation; this does not authorize edits or adoption."""
    contract = Path(contract_path)
    root = contract.parent
    start_path = root / "telemetry" / (phase_id + "-start.json")
    task_path = root / "tasks" / (phase_id + ".json")
    operations = root / "operations"
    context = scope.verify_phase_context(contract, value, repo, slice_id, phase_id, start_path, task_path, auth,
                                         workflow=workflow)
    start = context["start"]
    task = agent.load_task(operations, phase_id, check_live_role=False)
    declaration = workflow.guarded_load(operations / (phase_id + "-dispatch.json"), value)
    agent.validate_dispatch(task, declaration, start)
    workflow.require(task.get("role") == "implementer" and task.get("session_id") == start.get("agent_id"),
                     "Git pending work has another author")
    observed = agent.inspect(operations, phase_id)
    workflow.require(observed.get("status") in {"running", "uncertain", "result", "recovered-result", "process-failed",
                                                 "invalid-result", "incomplete-result"},
                     "Git pending work lacks an observed author operation")
    initial = inventory.genesis(contract, value, repo, workflow=workflow)
    current = inventory.capture(value, repo, workflow=workflow)
    before = inventory.verify_observation(start.get("slice_git_integration_inventory"), value, repo, slice_id, phase_id,
                                          contract, start["integration_checkpoint_sha256"], workflow=workflow)
    registered = workflow.scope_input(context["task"]["touched"], value)
    names = workflow.source_names(value, repo)
    paths = sorted(names.changed(before, current, missing=workflow.state.MISSING)
                   - names.keys(registered) - names.keys(prior_paths))
    if not paths:
        return []
    report = {"schema_version": 1, "unowned_paths": paths, "source": current,
              "genesis": {"path": initial["path"], "sha256": initial["sha256"]}}
    return inventory.verify_phase_report(contract, value, repo, slice_id, phase_id, start_path, task_path, auth, report,
                                         workflow=workflow)["paths"]


def allowed(contract_path, value, repo, slice_id, checkpoint_path, checkpoint_sha, saved, auth, at, *, workflow):
    """Rejoin only recorded attempts or validated earlier reconciliation paths."""
    retry = load("slice_repo_repair_retry")
    contract = Path(contract_path)
    root = contract.parent
    count = 0
    limit = value["autonomy"]["technical_retries"] + value["autonomy"].get("scope_reconciliation_retries", 0)
    for number in range(limit + 1):
        identifier = retry.identifier(checkpoint_sha, number)
        end_path = root / "telemetry" / (identifier + "-end.json")
        if not workflow.guarded_exists(end_path, value):
            break
        ended = workflow.guarded_load(end_path, value)
        if ended.get("status") == "passed":
            break
        count += 1
    details = {}
    retry.validate_chain(contract, value, repo, slice_id, checkpoint_path, checkpoint_sha, saved, count, at,
                         workflow=workflow, details=details)
    paths = set(details["reconciled"])
    if count <= limit:
        identifier = retry.identifier(checkpoint_sha, count)
        start_path = root / "telemetry" / (identifier + "-start.json")
        operation = root / "operations" / (identifier + "-task.json")
        end_path = root / "telemetry" / (identifier + "-end.json")
        if (workflow.guarded_exists(start_path, value) and workflow.guarded_exists(operation, value)
                and not workflow.guarded_exists(end_path, value)):
            paths.update(observe(contract, value, repo, slice_id, identifier, auth, workflow=workflow, prior_paths=frozenset(paths)))
    return sorted(paths)


def current_report(contract_path, value, repo, slice_id, record, auth, *, workflow):
    """Recheck a just-captured report before permitting a failed phase to close."""
    if record.get("event") != "phase-end" or record.get("status") == "passed":
        return []
    contract = Path(contract_path)
    phase_id = record["phase_id"]
    directory = contract.parent / repo / "slices" / slice_id / "repo-review-repair" / phase_id
    partial_path = directory / "partial-checkpoint.json"
    if record.get("checkpoint_path") != str(partial_path):
        return []
    workflow.require(record.get("checkpoint_sha256") == workflow.guarded_sha(partial_path, value)
                     and record.get("agent_id") == auth["starting_slices"][slice_id]["author_agent_id"],
                     "Git pending checkpoint lacks the observed original author")
    partial = workflow.guarded_load(partial_path, value)
    reference = partial.get("reconciliation") if isinstance(partial, dict) else None
    if reference is None:
        return []
    report_path = directory / "reconciliation.json"
    workflow.require(isinstance(reference, dict) and set(reference) == {"path", "sha256"}
                     and reference["path"] == str(report_path)
                     and reference["sha256"] == workflow.guarded_sha(report_path, value),
                     "Git pending reconciliation changed")
    saved = workflow.guarded_load(report_path, value)
    if not isinstance(saved, dict) or saved.get("kind") != "git-scope-v1":
        return []
    checked = inventory.verify_phase_report(contract, value, repo, slice_id, phase_id,
        contract.parent / "telemetry" / (phase_id + "-start.json"), contract.parent / "tasks" / (phase_id + ".json"),
        auth, saved.get("report"), workflow=workflow)
    expected = {"schema_version": 1, "kind": "git-scope-v1", "run_id": value["run_id"], "repo": repo,
                "slice_id": slice_id, "phase_id": phase_id, **checked, "report": saved["report"]}
    workflow.require(saved == expected and partial.get("start_sha256") == checked["start_sha256"]
                     and partial.get("task_sha256") == checked["task_sha256"], "Git pending reconciliation differs")
    return checked["paths"]
