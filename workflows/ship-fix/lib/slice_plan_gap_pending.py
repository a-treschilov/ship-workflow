"""Observe an active plan-gap author without claiming unfamiliar work."""

import importlib.util
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_plan_gap_pending_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def observe(contract_path, value, repo, slice_id, identifier, start, task, auth, prepared, *, workflow):
    """Return only uniquely owned changes observed in this actual running author operation."""
    contract = Path(contract_path)
    operations = contract.parent / "operations"
    agent = load("agent_operation")
    operation = agent.load_task(operations, identifier, check_live_role=False)
    declaration = workflow.guarded_load(operations / (identifier + "-dispatch.json"), value)
    agent.validate_dispatch(operation, declaration, start)
    workflow.require(operation.get("role") == "implementer" and operation.get("session_id") == start.get("agent_id"),
                     "Pending plan-gap work has another author")
    observed = agent.inspect(operations, identifier)
    workflow.require(observed.get("status") in {"running", "uncertain", "result", "recovered-result", "process-failed",
                                                 "invalid-result", "incomplete-result"},
                     "Pending plan-gap work has no observed author operation")
    actual = observed.get("agent") if isinstance(observed.get("agent"), dict) else {}
    session = actual.get("session_id", observed.get("session_id"))
    workflow.require((session is None and observed.get("status") in {"running", "uncertain", "process-failed",
                                                                       "invalid-result", "incomplete-result"})
                     or session == start["agent_id"], "Pending plan-gap work observed another author")
    context = start.get("slice_integration_source")
    workflow.require(isinstance(context, dict) and context.get("path") == task["integration_checkpoint_path"]
                     and context.get("sha256") == task["integration_checkpoint_sha256"]
                     and context.get("author_agent_id") == operation.get("session_id"),
                     "Pending plan-gap observation differs from its operation")
    checkpoint_sha = task["integration_checkpoint_sha256"]
    scope = load("slice_repo_scope_reconciliation")
    names = workflow.source_names(value, repo)
    schedule, _ = workflow.checked_slice_schedule(value, repo, value["slice_schedules"][repo]["path"])
    owners = scope.accepted_owners(value, repo, auth, names, workflow=workflow)
    events = workflow.history(contract.parent / repo, value)
    workflow.require(events and events[0][2].get("status") == "initialized", "Missing plan-gap initial source")
    inventory = start.get("slice_integration_inventory")
    git_inventory = start.get("slice_git_integration_inventory")
    workflow.require((inventory is None) != (git_inventory is None), "Pending plan-gap needs one full phase inventory")
    if inventory is not None:
        before = scope.verify_observation(inventory, value, repo, slice_id, identifier,
            workflow.guarded_sha(contract, value), checkpoint_sha, workflow=workflow)
        after = workflow.capture_non_git_inventory(value, repo)
        initial_path = events[0][2].get("non_git_inventory_path")
        workflow.require(isinstance(initial_path, str) and events[0][2].get("non_git_inventory_sha256")
                         == events[0][2].get("artifact_hashes", {}).get(initial_path)
                         == workflow.guarded_sha(initial_path, value), "Plan-gap initial inventory changed")
        initial = workflow.guarded_load(initial_path, value)["source"]
        registered = sorted(set(inventory.get("registered", [])) | set(prepared))
        paths = sorted(names.changed(before, after, missing=workflow.state.MISSING) - names.keys(registered))
        return (scope.reconcile(before, after, paths, registered, slice_id, schedule, owners, names,
                                workflow=workflow, initial=initial) if paths else [])
    git = load("git_slice_inventory")
    initial = git.genesis(contract, value, repo, workflow=workflow)
    before = git.verify_observation(git_inventory, value, repo, slice_id, identifier, contract, checkpoint_sha,
                                     workflow=workflow)
    after = git.capture(value, repo, workflow=workflow)
    registered = sorted(set(git_inventory.get("registered", [])) | set(prepared))
    paths = sorted(names.changed(before, after, missing=workflow.state.MISSING) - names.keys(registered))
    if not paths:
        return []
    preserved = workflow.guarded_load(initial["baselines"]["path"], value)["paths"] if initial.get("baselines") else ()
    return git.reconciled_paths(initial["source"], before, after, paths, registered, slice_id, schedule, owners, names,
                                workflow=workflow, value=value, excludes=initial["excludes"], preserved=preserved)
