"""Audit first-touch adoption records made by a slice author."""

import importlib.util
import os
from pathlib import Path


def validate(contract_path, value, repo, task_path, evidence, final, *, workflow):
    contract = Path(contract_path)
    directory = Path(evidence) / "adoptions"
    workflow.guard_path(directory, value)
    try:
        with workflow.state.open_directory(directory) as fd:
            entries = sorted(os.listdir(fd))
    except FileNotFoundError:
        return []
    if not entries:
        return []
    events = workflow.history(contract.parent / repo, value)
    if events and events[0][2].get("non_git_inventory_path") is None:
        spec = importlib.util.spec_from_file_location("ship_git_adoption_inventory", Path(__file__).with_name("git_slice_inventory.py"))
        git = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(git)
        sealed = []
        for name in entries:
            path = directory / name
            workflow.guard_path(path, value)
            sealed += git.verify_adoption(contract, value, repo, path, task_path, final, workflow=workflow)
        return sorted(set(sealed))
    workflow.require(events and value.get("telemetry_policy", {}).get("non_git_inventory_required") is True,
                     "Slice adoption requires the preserved initial inventory")
    inventory_path = events[0][2].get("non_git_inventory_path")
    workflow.require(isinstance(inventory_path, str), "Slice adoption inventory is missing")
    workflow.guard_path(inventory_path, value)
    inventory_hash = workflow.guarded_sha(inventory_path, value)
    workflow.require(events[0][2].get("artifact_hashes", {}).get(inventory_path) == inventory_hash
                     and events[0][2].get("non_git_inventory_sha256") == inventory_hash,
                     "Slice adoption inventory changed")
    inventory = workflow.guarded_load(inventory_path, value)
    workflow.require(isinstance(inventory, dict) and inventory.get("run_id") == value["run_id"]
                     and inventory.get("repo") == repo and inventory.get("contract_sha256") == workflow.guarded_sha(contract, value),
                     "Slice adoption inventory differs from the run")
    workflow.non_git_inventory.validate_manifest(inventory.get("source"), state=workflow.state)
    initial = inventory["source"]
    workflow.require(initial.get("repo_path") == final.get("repo_path"), "Slice adoption inventory belongs to another repository")
    names = workflow.state.PathNames(initial["repo_path"], workflow.repo_read_excludes(value, repo))
    initial_files, final_files = names.files(initial["files"]), names.files(final["files"])
    sealed = [inventory_path]
    for name in entries:
        path = directory / name
        workflow.guard_path(path, value)
        record = workflow.guarded_load(path, value)
        item = workflow.state.relative_path(record.get("path")) if isinstance(record, dict) else None
        baseline = record.get("baseline") if isinstance(record, dict) else None
        workflow.require(item is not None and name == workflow.state.digest(item) + ".json"
                         and set(record) == {"schema_version", "repo", "path", "task_path", "task_sha256",
                                             "inventory_path", "inventory_sha256", "baseline"}
                         and record.get("schema_version") == 1 and record.get("repo") == repo
                         and record.get("task_path") == str(task_path) and record.get("task_sha256") == workflow.guarded_sha(task_path, value)
                         and record.get("inventory_path") == inventory_path and record.get("inventory_sha256") == inventory_hash
                         and isinstance(baseline, dict) and isinstance(baseline.get("path"), str)
                         and names.key(baseline["path"]) == names.key(item)
                         and baseline.get("state") == initial_files.get(names.key(item), workflow.state.MISSING)
                         and names.key(item) in final_files, "Invalid slice adoption evidence")
        if final_files[names.key(item)] == workflow.state.MISSING:
            workflow.require(baseline["state"].get("kind") == "file", "Deleted adoption lacks original file content")
            target = Path(events[0][2]["baseline_dir"]) / item
            workflow.guard_path(target, value)
            workflow.require(workflow.state.file_state(target, pinned=True) == baseline["state"],
                             "Deleted adoption baseline changed")
        sealed.append(str(path))
    return sealed
