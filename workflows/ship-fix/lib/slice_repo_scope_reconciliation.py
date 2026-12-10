"""Check whether unregistered integration edits have a unique approved owner."""

import importlib.util
import json
from pathlib import Path

_spec = importlib.util.spec_from_file_location("ship_reconciliation_authorization",
                                                Path(__file__).with_name("slice_repo_repair_authorization.py"))
authorization = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(authorization)


def prompt_marker(paths):
    return "SLICE_INTEGRATION_RECONCILE=" + json.dumps(sorted(paths), ensure_ascii=True, separators=(",", ":"))


def candidates(paths, slice_id, schedule, accepted_owners, names, *, workflow):
    """Return uniquely owned paths; never infer ownership from a shared write scope."""
    workflow.require(isinstance(paths, list) and paths and all(isinstance(p, str) for p in paths),
                     "Integration reconciliation needs unregistered paths")
    items = {item["id"]: item for item in schedule["slices"]}
    workflow.require(slice_id in items, "Integration reconciliation has no approved slice")
    result = []
    seen = set()
    for value in paths:
        path = workflow.state.relative_path(value)
        key = names.key(path)
        workflow.require(key not in seen, "Integration reconciliation repeats a path")
        seen.add(key)
        scopes = sorted(identifier for identifier, item in items.items()
                        if workflow.in_scope(path, item["write_scope"], names))
        owners = set(accepted_owners.get(key, ()))
        workflow.require(scopes == [slice_id] and owners <= {slice_id},
                         "Integration reconciliation path lacks a unique approved owner")
        result.append(path)
    return sorted(result)


def reconcile(before, after, reported, registered, slice_id, schedule, accepted_owners, names, *, workflow, initial=None):
    """Bind scope reconciliation to changes observed during this exact author attempt."""
    workflow.non_git_inventory.validate_manifest(before, state=workflow.state)
    workflow.non_git_inventory.validate_manifest(after, state=workflow.state)
    workflow.require(before["repo_path"] == after["repo_path"] and Path(before["repo_path"]) == names.root,
                     "Integration inventory belongs to another repository")
    workflow.require(isinstance(registered, list) and all(isinstance(p, str) for p in registered)
                     and isinstance(reported, list) and all(isinstance(p, str) for p in reported),
                     "Invalid integration reconciliation paths")
    changed = names.changed(before, after, missing=workflow.state.MISSING)
    unregistered = names.keys(reported)
    workflow.require(unregistered and unregistered <= changed and not unregistered & names.keys(registered),
                     "Integration reconciliation does not match the observed author changes: "
                     + repr(sorted(unregistered)) + " vs " + repr(sorted(names.keys(reported))))
    deleted = unregistered - names.keys(after["files"])
    if deleted:
        workflow.require(isinstance(initial, dict), "An unregistered deletion needs its initial inventory")
        workflow.non_git_inventory.validate_manifest(initial, state=workflow.state)
        before_files, initial_files = names.files(before["files"]), names.files(initial["files"])
        workflow.require(initial["repo_path"] == before["repo_path"]
                         and all(before_files.get(key) == initial_files.get(key)
                                 and isinstance(initial_files.get(key), dict)
                                 and initial_files[key].get("kind") == "file" for key in deleted),
                         "An unregistered deletion needs unchanged preserved original content")
    return candidates(reported, slice_id, schedule, accepted_owners, names, workflow=workflow)


def observation(value, repo, slice_id, phase_id, contract_sha, checkpoint_sha, source, *, workflow, registered=None):
    """Represent the full pre-dispatch observation in the immutable phase start."""
    workflow.non_git_inventory.validate_manifest(source, state=workflow.state)
    workflow.require(value.get("telemetry_policy", {}).get("non_git_inventory_required") is True
                     and source["repo_path"] == str(workflow.guarded_resolve(Path(value["repo_paths"][repo]).absolute(), value)),
                     "Integration baseline needs the authorized non-Git repository")
    workflow.require(all(isinstance(item, str) and item for item in
                         (repo, slice_id, phase_id, contract_sha, checkpoint_sha)),
                     "Integration baseline lacks phase identity")
    result = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
            "phase_id": phase_id, "contract_sha256": contract_sha, "checkpoint_sha256": checkpoint_sha,
            "source": source}
    if registered is not None:
        workflow.require(isinstance(registered, list) and registered == sorted(set(registered))
                         and all(isinstance(item, str) and workflow.state.relative_path(item) == item for item in registered),
                         "Integration baseline has invalid registered paths")
        result["registered"] = registered
    return result


def verify_observation(record, value, repo, slice_id, phase_id, contract_sha, checkpoint_sha, *, workflow):
    workflow.require(isinstance(record, dict) and isinstance(record.get("source"), dict),
                     "Integration baseline observation is missing")
    expected = observation(value, repo, slice_id, phase_id, contract_sha, checkpoint_sha, record["source"],
                           workflow=workflow, registered=record.get("registered"))
    workflow.require(record == expected, "Integration baseline observation differs from its phase")
    return record["source"]


def match_scoped(full, scoped, names, *, workflow):
    """The full inventory and normal phase snapshot must agree on every scoped entry."""
    all_files, scoped_files = names.files(full["files"]), names.files(scoped["files"])
    workflow.require(full["repo_path"] == scoped["repo_path"] and full["head"] == scoped["head"]
                     and all(all_files.get(key, workflow.state.MISSING) == item for key, item in scoped_files.items()),
                     "Integration full inventory differs from its phase source")


def match_expected(full, expected, names, *, workflow):
    """Reject changes to reconciled paths between author attempts."""
    files = names.files(full["files"])
    workflow.require(all(files.get(key, workflow.state.MISSING) == item for key, item in expected.items()),
                     "Reconciled source changed between integration attempts")


def validate_report(report, expected_inventory, before, registered, slice_id, schedule, accepted_owners, names, *, workflow,
                    initial=None):
    """Accept only the scope helper's report tied to the original sealed inventory."""
    workflow.require(isinstance(report, dict)
                     and set(report) == {"schema_version", "unowned_paths", "source", "inventory"}
                     and report.get("schema_version") == 1
                     and isinstance(expected_inventory, dict)
                     and set(expected_inventory) == {"path", "sha256"}
                     and all(isinstance(item, str) and item for item in expected_inventory.values())
                     and report.get("inventory") == expected_inventory,
                     "Integration reconciliation inventory binding differs")
    return reconcile(before, report["source"], report["unowned_paths"], registered, slice_id, schedule,
                     accepted_owners, names, workflow=workflow, initial=initial)


def verify_phase_context(contract_path, value, repo, slice_id, phase_id, start_path, task_path, auth, *, workflow):
    """Bind reconciliation to an authorized slice phase and its artifact task."""
    contract, start_path, task_path = Path(contract_path), Path(start_path), Path(task_path)
    root = contract.parent
    workflow.require(start_path == root / "telemetry" / (phase_id + "-start.json")
                     and task_path == root / "tasks" / (phase_id + ".json"),
                     "Integration reconciliation has a foreign phase or task")
    start = workflow.guarded_load(start_path, value)
    task = workflow.guarded_load(task_path, value)
    workflow.require(isinstance(start, dict) and start.get("event") == "phase-start"
                     and start.get("run_id") == value["run_id"] and start.get("repo") == repo
                     and start.get("slice_id") == slice_id and start.get("phase_id") == phase_id
                     and start.get("phase") == "review-fix" and start.get("action") == "integration-fix"
                     and start.get("agent_id") == auth["starting_slices"][slice_id]["author_agent_id"]
                     and start.get("integration_checkpoint_sha256") == task.get("integration_checkpoint_sha256")
                     and start.get("integration_checkpoint_path") == task.get("integration_checkpoint_path")
                     and task.get("contract") == str(contract)
                     and task.get("slice_author_phase_id") == phase_id and task.get("repo") == repo
                     and task.get("slice_id") == slice_id, "Integration reconciliation phase differs")
    checkpoint_path = start.get("integration_checkpoint_path")
    workflow.require(isinstance(checkpoint_path, str)
                     and workflow.guarded_sha(checkpoint_path, value) == start["integration_checkpoint_sha256"],
                     "Integration reconciliation checkpoint changed")
    checkpoint = workflow.guarded_load(checkpoint_path, value)
    integration = start.get("slice_integration_source")
    workflow.require(isinstance(integration, dict) and isinstance(integration.get("authorization_path"), str)
                     and isinstance(integration.get("authorization_sha256"), str)
                     and workflow.guarded_sha(integration["authorization_path"], value) == integration["authorization_sha256"]
                     and workflow.guarded_load(integration["authorization_path"], value) == auth,
                     "Integration reconciliation authorization changed")
    verified = authorization.verify_historical(contract, repo, integration["authorization_path"],
                                                integration["authorization_sha256"], workflow=workflow)
    workflow.require(verified == auth, "Integration reconciliation authorization is not valid")
    workflow.require(isinstance(checkpoint, dict) and checkpoint.get("slice_id") == slice_id
                     and checkpoint.get("author_agent_id") == start["agent_id"]
                     and checkpoint.get("previous_state_sha256") == auth["starting_slices"][slice_id]["state_sha256"]
                     and checkpoint.get("authorization_path") == integration["authorization_path"]
                     and checkpoint.get("authorization_sha256") == integration["authorization_sha256"]
                     and checkpoint.get("contract_sha256") == workflow.guarded_sha(contract, value),
                     "Integration reconciliation checkpoint differs from authorization")
    return {"start": start, "task": task, "start_path": start_path, "task_path": task_path}


def accepted_owners(value, repo, auth, names, *, workflow):
    """Re-derive ownership only from sealed accepted starting states."""
    owners = {}
    for identifier, ref in auth["starting_slices"].items():
        workflow.require(workflow.guarded_sha(ref["state_path"], value) == ref["state_sha256"],
                         "Integration reconciliation accepted owner changed")
        event = workflow.guarded_load(ref["state_path"], value)
        workflow.require(event.get("status") == "accepted" and event.get("author_agent_id") == ref["author_agent_id"],
                         "Integration reconciliation owner is not accepted")
        for path in names.keys(event["touched"]):
            owners.setdefault(path, []).append(identifier)
    return owners


def verify_phase_report(contract_path, value, repo, slice_id, phase_id, start_path, task_path, auth, report, *, workflow):
    """Re-derive attribution from a bound phase, original inventory and accepted slice histories."""
    contract = Path(contract_path)
    root = contract.parent
    context = verify_phase_context(contract, value, repo, slice_id, phase_id, start_path, task_path, auth, workflow=workflow)
    start, task = context["start"], context["task"]
    start_path, task_path = context["start_path"], context["task_path"]
    before = verify_observation(start.get("slice_integration_inventory"), value, repo, slice_id, phase_id,
                                workflow.guarded_sha(contract, value), start["integration_checkpoint_sha256"], workflow=workflow)
    scoped = start.get("repair_source", {}).get("manifest")
    workflow.require(isinstance(scoped, dict), "Integration reconciliation lacks its scoped phase source")
    names = workflow.source_names(value, repo)
    match_scoped(before, scoped, names, workflow=workflow)
    history = workflow.history(root / repo, value)
    workflow.require(history, "Integration reconciliation lacks repository history")
    initial = history[0][2]
    inventory_path, inventory_sha = initial.get("non_git_inventory_path"), initial.get("non_git_inventory_sha256")
    workflow.require(isinstance(inventory_path, str) and isinstance(inventory_sha, str)
                     and initial.get("artifact_hashes", {}).get(inventory_path) == inventory_sha
                     and workflow.guarded_sha(inventory_path, value) == inventory_sha,
                     "Integration reconciliation original inventory changed")
    inventory = workflow.guarded_load(inventory_path, value)
    workflow.require(isinstance(inventory, dict) and inventory.get("run_id") == value["run_id"]
                     and inventory.get("repo") == repo
                     and inventory.get("contract_sha256") == workflow.guarded_sha(contract, value),
                     "Integration reconciliation inventory belongs to another run")
    workflow.non_git_inventory.validate_manifest(inventory.get("source"), state=workflow.state)
    workflow.require(inventory["source"]["repo_path"] == before["repo_path"],
                     "Integration reconciliation inventories belong to different repositories")
    schedule, _ = workflow.checked_slice_schedule(value, repo, value["slice_schedules"][repo]["path"])
    owners = accepted_owners(value, repo, auth, names, workflow=workflow)
    registered = start["slice_integration_inventory"].get("registered")
    workflow.require(isinstance(registered, list), "Integration reconciliation lacks its original registered paths")
    selected = validate_report(report, {"path": inventory_path, "sha256": inventory_sha}, before,
                               registered, slice_id, schedule, owners, names, workflow=workflow,
                               initial=inventory["source"])
    return {"paths": selected, "start_sha256": workflow.guarded_sha(start_path, value),
            "task_sha256": workflow.guarded_sha(task_path, value), "inventory_sha256": inventory_sha}
