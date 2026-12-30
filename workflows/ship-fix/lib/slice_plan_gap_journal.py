"""Bind a plan-gap author's prepared paths to preserved run-start baselines."""

import importlib.util
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_plan_gap_journal_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def journal_scope(contract, value, repo, slice_id, task, *, workflow):
    """Use the original author's scope for its preserved first-touch journal."""
    if task.get("slice_failed_check") is not True:
        return task["write_scope"]
    rows = workflow.history(contract.parent / repo / "slices" / slice_id, value)
    workflow.require(bool(rows), "Original slice task is missing")
    first = rows[0][2]
    path = first.get("implementation_task_path")
    workflow.require(isinstance(path, str) and first.get("artifact_hashes", {}).get(path)
                     == workflow.guarded_sha(path, value), "Original slice task changed")
    original = workflow.guarded_load(path, value)
    workflow.require(isinstance(original, dict) and original.get("contract") == str(contract)
                     and original.get("repo") == repo and original.get("slice_id") == slice_id
                     and all(original.get(key) == task.get(key) for key in ("repo_path", "touched", "baseline_dir"))
                     and isinstance(original.get("write_scope"), list), "Original slice journal differs")
    return original["write_scope"]


def snapshot(contract_path, value, repo, slice_id, identifier, task_path, *, workflow):
    """Observe immutable first-touch records without claiming that the phase succeeded."""
    contract, task_path = Path(contract_path), Path(task_path)
    workflow.require(task_path == contract.parent / "tasks" / (identifier + ".json"), "Invalid plan-gap journal task")
    task = workflow.guarded_load(task_path, value)
    workflow.require(isinstance(task, dict) and task.get("contract") == str(contract) and task.get("repo") == repo
                     and task.get("slice_id") == slice_id and task.get("slice_author_phase_id") == identifier
                     and ((task.get("slice_plan_gap") is True) != (task.get("slice_failed_check") is True)),
                     "Integration journal belongs to another task")
    policies = workflow.read_policy(value)
    root = workflow.guarded_resolve(Path(task["repo_path"]).absolute(), value)
    scope = workflow.guarded_resolve(Path(task["touched"]).absolute(), value)
    baseline = workflow.guarded_resolve(Path(task["baseline_dir"]).absolute(), value)
    journal = workflow.state.touched_scope.read(workflow.state, scope, repo, root, baseline, policies)
    names = workflow.source_names(value, repo)
    touched = workflow.scope_input(str(scope), value)
    if journal is None:
        workflow.require(not touched, "Plan-gap touched paths have no first-touch journal")
        journal_hashes = {}
    else:
        workflow.state.touched_scope.observations(workflow.state, journal, root, baseline, policies)
        workflow.require(names.keys(touched) == names.keys(journal["initial"] | journal["confirmed"]),
                         "Plan-gap touched paths differ from the journal")
        scope_binding = workflow.state.touched_scope.binding_path(scope)
        scope_metadata = journal["directory"] / "scope.json"
        journal_hashes = {str(scope_binding): workflow.guarded_sha(scope_binding, value),
                          str(scope_metadata): workflow.guarded_sha(scope_metadata, value)}
    events = workflow.history(contract.parent / repo, value)
    workflow.require(events and events[0][2].get("status") == "initialized", "Plan-gap initialization is missing")
    genesis = events[0][2]
    inventory_path, inventory_sha = genesis.get("non_git_inventory_path"), genesis.get("non_git_inventory_sha256")
    if inventory_path is not None:
        workflow.require(isinstance(inventory_sha, str) and genesis.get("artifact_hashes", {}).get(inventory_path) == inventory_sha
                         and workflow.guarded_sha(inventory_path, value) == inventory_sha, "Plan-gap initial inventory changed")
        initial = workflow.guarded_load(inventory_path, value)["source"]
        workflow.non_git_inventory.validate_manifest(initial, state=workflow.state)
        binding = {"kind": "non-git", "path": inventory_path, "sha256": inventory_sha}
    else:
        git = load("git_slice_inventory").genesis(contract, value, repo, workflow=workflow)
        initial = git["source"]
        workflow.require(git.get("baselines") is not None and git["baselines"]["directory"] == str(baseline),
                         "Plan-gap Git baselines are unavailable")
        binding = {"kind": "git", "path": git["path"], "sha256": git["sha256"], "baselines": git["baselines"]}
    workflow.require(initial["repo_path"] == str(root), "Plan-gap initial inventory belongs to another repository")
    initial_files = names.files(initial["files"])
    scope_paths = journal_scope(contract, value, repo, slice_id, task, workflow=workflow)
    guard = lambda item: workflow.state.guard_excluded_paths(Path(item).absolute(), policies, pinned=bool(policies))
    entries = {}
    for path, prepared in sorted(journal["prepared"].items()) if journal else ():
        record = workflow.state.baseline_record(root, baseline, path, guard=guard, pinned=True)
        target = workflow.state.safe_path(baseline, path, guard=guard)
        workflow.require(record is not None and record == prepared.get("baseline")
                         and record["state"] == initial_files.get(names.key(path), workflow.state.MISSING)
                         and workflow.state.file_state(target, pinned=True) == record["state"]
                         and workflow.in_scope(path, scope_paths, names),
                         "Plan-gap first-touch baseline differs from run start")
        prepared_path = journal["directory"] / "prepared" / (workflow.state.digest(path) + ".json")
        marker_path = workflow.state.baseline_marker_directory(baseline) / (workflow.state.digest(record["path"]) + ".json")
        refs = {str(prepared_path): workflow.guarded_sha(prepared_path, value),
                str(marker_path): workflow.guarded_sha(marker_path, value)}
        if path in journal["confirmed"]:
            confirmed = journal["directory"] / "confirmed" / (workflow.state.digest(path) + ".json")
            refs[str(confirmed)] = workflow.guarded_sha(confirmed, value)
        if "adoption_path" in prepared:
            adoption = prepared["adoption_path"]
            refs[adoption] = workflow.guarded_sha(adoption, value)
        entries[path] = {"baseline": record, "confirmed": path in journal["confirmed"], "artifact_hashes": refs}
    return {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id, "phase_id": identifier,
            "contract_sha256": workflow.guarded_sha(contract, value), "task_path": str(task_path),
            "task_sha256": workflow.guarded_sha(task_path, value), "initial_inventory": binding,
            "journal_absent": journal is None, "journal_hashes": journal_hashes, "touched": touched, "prepared": entries}


def verify(contract_path, value, repo, slice_id, identifier, task_path, saved, *, workflow):
    """Audit the recorded first-touch subset even after later attempts add journal entries."""
    contract, task_path = Path(contract_path), Path(task_path)
    workflow.require(isinstance(saved, dict) and set(saved) == {"schema_version", "run_id", "repo", "slice_id", "phase_id",
                     "contract_sha256", "task_path", "task_sha256", "initial_inventory", "journal_absent", "journal_hashes", "touched", "prepared"}
                     and saved.get("schema_version") == 1 and saved.get("run_id") == value["run_id"]
                     and saved.get("repo") == repo and saved.get("slice_id") == slice_id and saved.get("phase_id") == identifier
                     and saved.get("contract_sha256") == workflow.guarded_sha(contract, value)
                     and saved.get("task_path") == str(task_path) and saved.get("task_sha256") == workflow.guarded_sha(task_path, value),
                     "Invalid historical plan-gap journal snapshot")
    task = workflow.guarded_load(task_path, value)
    workflow.require(isinstance(task, dict)
                     and ((task.get("slice_plan_gap") is True) != (task.get("slice_failed_check") is True))
                     and task.get("slice_author_phase_id") == identifier and task.get("repo") == repo
                     and task.get("slice_id") == slice_id and task.get("contract") == str(contract),
                     "Historical plan-gap journal task differs")
    policies = workflow.read_policy(value)
    root = workflow.guarded_resolve(Path(task["repo_path"]).absolute(), value)
    scope = workflow.guarded_resolve(Path(task["touched"]).absolute(), value)
    baseline = workflow.guarded_resolve(Path(task["baseline_dir"]).absolute(), value)
    journal = workflow.state.touched_scope.read(workflow.state, scope, repo, root, baseline, policies)
    workflow.require(type(saved["journal_absent"]) is bool, "Invalid historical plan-gap journal presence")
    if saved["journal_absent"]:
        workflow.require(saved["journal_hashes"] == {} and saved["touched"] == [] and saved["prepared"] == {},
                         "Invalid absent plan-gap journal snapshot")
    else:
        workflow.require(journal is not None, "Historical plan-gap journal is missing")
        expected_hashes = {str(workflow.state.touched_scope.binding_path(scope)), str(journal["directory"] / "scope.json")}
        workflow.require(isinstance(saved["journal_hashes"], dict) and set(saved["journal_hashes"]) == expected_hashes
                         and all(workflow.guarded_sha(path, value) == digest for path, digest in saved["journal_hashes"].items()),
                         "Historical plan-gap journal metadata changed")
    events = workflow.history(contract.parent / repo, value)
    workflow.require(events and events[0][2].get("status") == "initialized", "Plan-gap initialization is missing")
    initial_event = events[0][2]
    if initial_event.get("non_git_inventory_path") is not None:
        path, digest = initial_event["non_git_inventory_path"], initial_event["non_git_inventory_sha256"]
        workflow.require(initial_event.get("artifact_hashes", {}).get(path) == digest == workflow.guarded_sha(path, value),
                         "Historical plan-gap initial inventory changed")
        initial = workflow.guarded_load(path, value)["source"]
        workflow.non_git_inventory.validate_manifest(initial, state=workflow.state)
        binding = {"kind": "non-git", "path": path, "sha256": digest}
    else:
        git = load("git_slice_inventory").genesis(contract, value, repo, workflow=workflow)
        workflow.require(git.get("baselines") is not None and git["baselines"]["directory"] == str(baseline),
                         "Historical plan-gap Git baselines are unavailable")
        initial = git["source"]
        binding = {"kind": "git", "path": git["path"], "sha256": git["sha256"], "baselines": git["baselines"]}
    workflow.require(saved["initial_inventory"] == binding and initial["repo_path"] == str(root),
                     "Historical plan-gap initial binding differs")
    workflow.require(isinstance(saved["touched"], list) and isinstance(saved["prepared"], dict),
                     "Invalid historical plan-gap touched paths")
    names = workflow.source_names(value, repo)
    initial_files = names.files(initial["files"])
    scope_paths = journal_scope(contract, value, repo, slice_id, task, workflow=workflow)
    guard = lambda item: workflow.state.guard_excluded_paths(Path(item).absolute(), policies, pinned=bool(policies))
    confirmed = set()
    for path, entry in saved["prepared"].items():
        workflow.require(isinstance(entry, dict) and set(entry) == {"baseline", "confirmed", "artifact_hashes"}
                         and type(entry["confirmed"]) is bool and path in journal["prepared"],
                         "Invalid historical plan-gap prepared path")
        prepared = journal["prepared"][path]
        record = workflow.state.baseline_record(root, baseline, path, guard=guard, pinned=True)
        target = workflow.state.safe_path(baseline, path, guard=guard)
        workflow.require(isinstance(record, dict) and record == entry["baseline"] == prepared.get("baseline")
                         and record["state"] == initial_files.get(names.key(path), workflow.state.MISSING)
                         and workflow.state.file_state(target, pinned=True) == record["state"]
                         and workflow.in_scope(path, scope_paths, names), "Historical plan-gap baseline changed")
        refs = {str(journal["directory"] / "prepared" / (workflow.state.digest(path) + ".json")),
                str(workflow.state.baseline_marker_directory(baseline) / (workflow.state.digest(record["path"]) + ".json"))}
        if entry["confirmed"]:
            workflow.require(path in journal["confirmed"], "Historical plan-gap confirmation disappeared")
            confirmed.add(path)
            refs.add(str(journal["directory"] / "confirmed" / (workflow.state.digest(path) + ".json")))
        if "adoption_path" in prepared:
            refs.add(prepared["adoption_path"])
        hashes = entry["artifact_hashes"]
        workflow.require(isinstance(hashes, dict) and set(hashes) == refs
                         and all(workflow.guarded_sha(item, value) == digest for item, digest in hashes.items()),
                         "Historical plan-gap first-touch evidence changed")
    if not saved["journal_absent"]:
        workflow.require(names.keys(saved["touched"]) == names.keys(journal["initial"] | confirmed),
                         "Historical plan-gap touched paths differ")
    return saved
