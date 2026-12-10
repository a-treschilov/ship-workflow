"""Bind new Git slice paths to a sealed initialization snapshot."""

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location("ship_git_reconcile_scope",
                                                Path(__file__).with_name("slice_repo_scope_reconciliation.py"))
scope = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scope)


def genesis(contract_path, value, repo, *, workflow):
    """Verify the actual initialized Git scope record, including empty additions."""
    contract = Path(contract_path)
    events = workflow.history(contract.parent / repo, value)
    workflow.require(events and events[0][2].get("status") == "initialized", "Missing Git initialization")
    initial = events[0][2]
    workflow.bound(value, repo, initial)
    workflow.audit_autonomy_scope(str(contract), value, repo, events, 0)
    path, expected = initial.get("slice_source_scope_path"), initial.get("slice_source_scope_sha256")
    workflow.require(isinstance(path, str) and isinstance(expected, str)
                     and initial.get("artifact_hashes", {}).get(path) == expected
                     and workflow.guarded_sha(path, value) == expected,
                     "Git initialization did not seal the complete slice scope")
    descriptor = workflow.guarded_load(initial["autonomy_scope_descriptor_path"], value)
    source = workflow.manifest(value, repo, initial["initial_manifest"])
    workflow.validate_slice_source_scope(str(contract), value, repo, descriptor, path, source, current=False)
    record = workflow.guarded_load(path, value)
    workflow.require(record.get("source") == source, "Git initialization scope source differs")
    result = {"path": path, "sha256": expected, "source": source, "excludes": initial.get("excludes", [])}
    baseline_path = initial.get("git_slice_baselines_path")
    if baseline_path is not None:
        baseline_sha = initial.get("git_slice_baselines_sha256")
        workflow.require(isinstance(baseline_sha, str) and initial.get("artifact_hashes", {}).get(baseline_path) == baseline_sha,
                         "Git baseline initialization is not sealed")
        baseline = workflow.validate_git_slice_baselines(contract, value, repo, descriptor, path, expected,
                                                          baseline_path, baseline_sha, verify_contents=False)
        workflow.require(baseline["baseline_dir"] == initial.get("baseline_dir"), "Git baseline directory changed")
        result["baselines"] = {"path": baseline_path, "sha256": baseline_sha, "directory": baseline["baseline_dir"]}
    return result


def reconciled_paths(initial, before, after, reported, registered, slice_id, schedule, accepted_owners, names, *, workflow, value,
              excludes=(), preserved=()):
    """Allow only unique paths with preserved initial state and no intervening edits."""
    for item in (initial, before, after):
        workflow.require(isinstance(item, dict) and set(item) == {"repo_path", "head", "files", "fingerprint"}
                         and isinstance(item.get("files"), dict)
                         and item.get("fingerprint") == workflow.state.digest(
                             {key: item[key] for key in ("repo_path", "head", "files")}),
                         "Invalid Git integration source observation")
    workflow.require(initial["repo_path"] == before["repo_path"] == after["repo_path"] == str(names.root)
                     and initial["head"] == before["head"] == after["head"], "Git source identity changed")
    workflow.require(isinstance(reported, list) and reported and all(isinstance(item, str) for item in reported)
                     and isinstance(registered, list), "Invalid Git reconciliation paths")
    for path in reported:
        workflow.state.relative_path(path)
        workflow.require(not names.excluded(path, include_ancestors=True), "Git reconciliation intersects read exclusions")
        workflow.require(not names.intersects(path, [*workflow.state.DEFAULT_EXCLUDES, *excludes]),
                         "Git reconciliation intersects source exclusions")
        workflow.guard_path(Path(initial["repo_path"]) / path, value)
    initial_files, before_files, after_files = (names.files(item["files"]) for item in (initial, before, after))
    keys = names.keys(reported)
    changed = names.changed(before, after, missing=workflow.state.MISSING)
    workflow.require(keys <= changed and not keys & names.keys(registered)
                     and all(before_files.get(key, workflow.state.MISSING) == initial_files.get(key, workflow.state.MISSING)
                             and (initial_files.get(key, workflow.state.MISSING) == workflow.state.MISSING
                                  or key in names.keys(preserved))
                             and (after_files.get(key, {}).get("kind") == "file"
                                  or (after_files.get(key, workflow.state.MISSING) == workflow.state.MISSING
                                      and initial_files.get(key, {}).get("kind") == "file")) for key in keys),
                     "Git reconciliation needs a preserved initial state without intervening edits")
    return scope.candidates(reported, slice_id, schedule, accepted_owners, names, workflow=workflow)


def capture(value, repo, *, workflow):
    """Capture tracked, untracked and approved-slice files without reading excluded paths."""
    root = Path(value["repo_paths"][repo]).absolute()
    workflow.require(workflow.guarded_exists(root / ".git", value), "Git integration needs a Git repository")
    contract = Path(value["_contract_path"])
    original = genesis(contract, value, repo, workflow=workflow)
    events = workflow.history(contract.parent / repo, value)
    initial = events[0][2]
    schedule, _ = workflow.checked_slice_schedule(value, repo, value["slice_schedules"][repo]["path"])
    patterns = [pattern for item in schedule["slices"] for pattern in item["write_scope"]]
    names = workflow.source_names(value, repo)
    exclusions = [*workflow.state.DEFAULT_EXCLUDES, *initial.get("excludes", [])]
    paths = workflow.slice_capture_paths(value, repo, patterns)
    permitted = {path for path in paths if not names.intersects(path, exclusions)}
    source_scope = sorted(set(initial.get("scope", [])) | set(initial.get("source_scope", [])) | permitted)
    current = workflow.state.capture(root, source_scope, initial.get("excludes", []),
                                     workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
    workflow.require(paths == workflow.slice_capture_paths(value, repo, patterns)
                     and current == workflow.state.capture(root, source_scope, initial.get("excludes", []),
                         workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value)),
                     "Git integration source changed during capture")
    workflow.require(current["repo_path"] == original["source"]["repo_path"]
                     and current["head"] == original["source"]["head"], "Git source identity changed")
    return current


def observation(value, repo, slice_id, phase_id, contract_sha, checkpoint_sha, genesis_ref, source, registered, *, workflow):
    """Represent a Git phase-start source and its immutable initialization proof."""
    workflow.require(isinstance(genesis_ref, dict) and set(genesis_ref) == {"path", "sha256"}
                     and all(isinstance(item, str) and item for item in genesis_ref.values()),
                     "Invalid Git initialization reference")
    workflow.require(isinstance(source, dict) and set(source) == {"repo_path", "head", "files", "fingerprint"}
                     and isinstance(source.get("files"), dict)
                     and source.get("fingerprint") == workflow.state.digest(
                         {key: source[key] for key in ("repo_path", "head", "files")}),
                     "Invalid Git phase source")
    workflow.require(isinstance(registered, list) and all(isinstance(item, str) and workflow.state.relative_path(item) == item
                                                          for item in registered)
                     and registered == sorted(set(registered)), "Invalid Git registered paths")
    workflow.require(all(isinstance(item, str) and item for item in (repo, slice_id, phase_id, contract_sha, checkpoint_sha)),
                     "Git integration observation lacks phase identity")
    return {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
            "phase_id": phase_id, "contract_sha256": contract_sha, "checkpoint_sha256": checkpoint_sha,
            "genesis": genesis_ref, "source": source, "registered": registered}


def verify_observation(record, value, repo, slice_id, phase_id, contract_path, checkpoint_sha, *, workflow):
    workflow.require(isinstance(record, dict), "Missing Git phase source")
    initial = genesis(contract_path, value, repo, workflow=workflow)
    expected = observation(value, repo, slice_id, phase_id, workflow.guarded_sha(contract_path, value), checkpoint_sha,
        {"path": initial["path"], "sha256": initial["sha256"]}, record.get("source"), record.get("registered"), workflow=workflow)
    workflow.require(record == expected and record["source"]["repo_path"] == initial["source"]["repo_path"]
                     and record["source"]["head"] == initial["source"]["head"], "Git phase observation changed")
    return record["source"]


def verify_phase_report(contract_path, value, repo, slice_id, phase_id, start_path, task_path, auth, report, *, workflow):
    """Re-derive new-file attribution from a bound Git phase and sealed initialization."""
    contract = Path(contract_path)
    context = scope.verify_phase_context(contract, value, repo, slice_id, phase_id, start_path, task_path, auth,
                                         workflow=workflow)
    start = context["start"]
    initial = genesis(contract, value, repo, workflow=workflow)
    reference = {"path": initial["path"], "sha256": initial["sha256"]}
    workflow.require(isinstance(report, dict) and set(report) == {"schema_version", "unowned_paths", "source", "genesis"}
                     and report.get("schema_version") == 1 and report.get("genesis") == reference,
                     "Git integration report has another initialization")
    before = verify_observation(start.get("slice_git_integration_inventory"), value, repo, slice_id, phase_id, contract,
                                start["integration_checkpoint_sha256"], workflow=workflow)
    scoped = start.get("repair_source", {}).get("manifest")
    workflow.require(isinstance(scoped, dict), "Git integration lacks its scoped phase source")
    names = workflow.source_names(value, repo)
    scope.match_scoped(before, scoped, names, workflow=workflow)
    schedule, _ = workflow.checked_slice_schedule(value, repo, value["slice_schedules"][repo]["path"])
    owners = scope.accepted_owners(value, repo, auth, names, workflow=workflow)
    registered = start["slice_git_integration_inventory"]["registered"]
    paths = reconciled_paths(initial["source"], before, report["source"], report["unowned_paths"], registered,
        slice_id, schedule, owners, names, workflow=workflow, value=value, excludes=initial["excludes"],
        preserved=workflow.guarded_load(initial["baselines"]["path"], value)["paths"] if initial.get("baselines") else ())
    return {"paths": paths, "start_sha256": workflow.guarded_sha(context["start_path"], value),
            "task_sha256": workflow.guarded_sha(context["task_path"], value), "genesis_sha256": initial["sha256"]}


def verify_adoption(contract_path, value, repo, path, task_path, final, *, workflow):
    """Audit a new-file adoption against the immutable Git initialization proof."""
    contract, path, task_path = Path(contract_path), Path(path), Path(task_path)
    record = workflow.guarded_load(path, value)
    workflow.require(isinstance(record, dict) and set(record) == {"schema_version", "kind", "repo", "path", "task_path",
                     "task_sha256", "genesis_path", "genesis_sha256", "baseline"} and record.get("schema_version") == 1
                     and record.get("kind") == "git-scope-v1" and record.get("repo") == repo,
                     "Invalid Git adoption evidence")
    initial = genesis(contract, value, repo, workflow=workflow)
    name = workflow.state.relative_path(record.get("path"))
    names = workflow.source_names(value, repo)
    workflow.require(not names.excluded(name, include_ancestors=True)
                     and not names.intersects(name, [*workflow.state.DEFAULT_EXCLUDES, *initial["excludes"]]),
                     "Git adoption intersects an excluded path")
    workflow.guard_path(Path(initial["source"]["repo_path"]) / name, value)
    before, after = names.files(initial["source"]["files"]), names.files(final["files"])
    baseline = record.get("baseline")
    initial_state = before.get(names.key(name), workflow.state.MISSING)
    workflow.require(path.name == workflow.state.digest(name) + ".json"
                     and record.get("task_path") == str(task_path)
                     and record.get("task_sha256") == workflow.guarded_sha(task_path, value)
                     and (record.get("genesis_path"), record.get("genesis_sha256")) == (initial["path"], initial["sha256"])
                     and isinstance(baseline, dict) and isinstance(baseline.get("path"), str)
                     and names.key(baseline["path"]) == names.key(name) and baseline.get("state") == initial_state
                     and (after.get(names.key(name), {}).get("kind") == "file"
                          or (after.get(names.key(name), workflow.state.MISSING) == workflow.state.MISSING
                              and initial_state.get("kind") == "file")), "Invalid Git adoption evidence")
    task = workflow.guarded_load(task_path, value)
    workflow.require(isinstance(task, dict) and isinstance(task.get("baseline_dir"), str),
                     "Git adoption task lacks its baseline directory")
    policies = workflow.read_policy(value)
    guard = lambda item: workflow.state.guard_excluded_paths(Path(item).absolute(), policies, pinned=bool(policies))
    saved = workflow.state.baseline_record(Path(initial["source"]["repo_path"]), Path(task["baseline_dir"]), name,
                                           guard=guard, pinned=True)
    target = guard(Path(task["baseline_dir"]) / name)
    workflow.require(saved == baseline and workflow.state.file_state(target, pinned=True) == initial_state,
                     "Git adoption preserved baseline changed")
    if initial_state != workflow.state.MISSING:
        preserved = initial.get("baselines")
        workflow.require(isinstance(preserved, dict) and task["baseline_dir"] == preserved["directory"],
                         "Git adoption lacks preserved initial content")
        baseline_record = workflow.guarded_load(preserved["path"], value)
        workflow.require(names.key(name) in names.keys(baseline_record["paths"]), "Git adoption path was not preserved")
    return [str(path), initial["path"], str(task_path)]
