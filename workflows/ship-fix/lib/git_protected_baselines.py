"""Preserve Git-invisible work before an author can modify it."""

import importlib.util
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets


def load(name):
    spec = importlib.util.spec_from_file_location("ship_git_protected_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


inventory = load("git_worktree_inventory")
base = inventory.base


def expected_record(contract, value, repo, phase_id, source, paths, candidate, *, workflow):
    workflow.require(repo in value.get("repo_paths", {}) and isinstance(phase_id, str)
                     and re.fullmatch(r"[A-Za-z0-9_-]+", phase_id) is not None, "Invalid protected Git phase")
    root = workflow.guarded_resolve(Path(value["repo_paths"][repo]).absolute(), value)
    workflow.require(source.get("repo_path") == str(root), "Protected baseline belongs to another repository")
    workflow.require(isinstance(paths, (list, tuple)) and all(isinstance(item, str) for item in paths)
                     and list(paths) == sorted(set(paths)), "Invalid protected Git paths")
    for path in paths:
        workflow.state.relative_path(path)
    states = {path: source["files"].get(path, workflow.state.MISSING) for path in paths}
    return {"schema_version": 1, "kind": "git-protected-v1", "run_id": value["run_id"], "repo": repo,
            "phase_id": phase_id, "contract_sha256": workflow.guarded_sha(contract, value),
            "source_fingerprint": source["fingerprint"], "states": states, "baseline_dir": str(candidate / "baselines")}


def verify(reference, contract, value, repo, phase_id, source, paths, *, workflow, deadline=None):
    contract = workflow.guarded_resolve(Path(contract).absolute(), value)
    inventory.validate_manifest(source, state=workflow.state)
    workflow.require(isinstance(reference, dict) and set(reference) == {"path", "sha256"}
                     and all(isinstance(item, str) and item for item in reference.values()), "Invalid protected baseline reference")
    path = Path(reference["path"])
    directory = contract.parent / repo / "author" / phase_id / "protected-baselines"
    workflow.require(path.is_absolute() and path.name == "baselines.json" and path.parent.parent == directory
                     and re.fullmatch(r"candidate-[0-9a-f]{32}", path.parent.name) is not None,
                     "Protected baseline path is outside its author phase")
    workflow.guard_path(path, value)
    workflow.require(workflow.guarded_sha(path, value) == reference["sha256"], "Protected baseline record changed")
    record = workflow.guarded_load(path, value)
    workflow.require(workflow.state.capture_bytes(path) == (json.dumps(record, sort_keys=True, ensure_ascii=True) + "\n").encode(),
                     "Protected baseline record is not canonical")
    expected = expected_record(contract, value, repo, phase_id, source, paths, path.parent, workflow=workflow)
    workflow.require(record == expected, "Protected baseline differs from its phase source")
    policies = workflow.read_policy(value)
    guard = lambda item: workflow.state.guard_excluded_paths(Path(item).absolute(), policies, pinned=bool(policies))
    for relative, wanted in record["states"].items():
        if deadline is not None and datetime.now(timezone.utc) >= deadline:
            raise TimeoutError("Run deadline reached during protected baseline verification")
        marker = workflow.state.baseline_marker_directory(Path(record["baseline_dir"])) / (workflow.state.digest(relative) + ".json")
        target = Path(record["baseline_dir"]) / relative
        guard(marker)
        guard(target.parent)
        payload = json.loads(workflow.state.capture_bytes(marker))
        workflow.require(payload == {"path": relative, "state": wanted}, "Protected baseline marker changed")
        if wanted == workflow.state.MISSING or wanted.get("kind") == "special":
            workflow.require(not workflow.state.guarded_exists(target, policies), "Unexpected protected baseline content")
        else:
            info = workflow.state.capture_lstat(target)
            workflow.require(base.entry_state(target, info, state=workflow.state, deadline=deadline) == wanted, "Protected baseline content changed")
    return record


def prepare_or_reuse(contract, value, repo, phase_id, source, paths, *, workflow, journal, deadline=None,
                     inventory_access=None):
    contract = workflow.guarded_resolve(Path(contract).absolute(), value)
    inventory_access = inventory if inventory_access is None else inventory_access
    inventory.validate_manifest(source, state=workflow.state)
    directory = contract.parent / repo / "author" / phase_id / "protected-baselines"
    workflow.guard_path(directory, value)
    try:
        with workflow.state.open_directory(directory) as fd:
            entries = sorted(os.listdir(fd))
    except FileNotFoundError:
        entries = []
    for name in entries:
        if deadline is not None and datetime.now(timezone.utc) >= deadline:
            raise TimeoutError("Run deadline reached during protected baseline recovery")
        if re.fullmatch(r"candidate-[0-9a-f]{32}", name) is None:
            continue
        path = directory / name / "baselines.json"
        workflow.guard_path(path, value)
        if not workflow.guarded_exists(path, value):
            continue
        reference = {"path": str(path), "sha256": workflow.guarded_sha(path, value)}
        record = workflow.guarded_load(path, value)
        if record == expected_record(contract, value, repo, phase_id, source, paths, path.parent, workflow=workflow):
            verify(reference, contract, value, repo, phase_id, source, paths, workflow=workflow, deadline=deadline)
            current = inventory_access.capture(value["repo_paths"][repo], contract.parent, value, repo,
                                               workflow=workflow, deadline=deadline)
            workflow.require(workflow.state.same_source(source, current, workflow.repo_read_excludes(value, repo)),
                             "Git source changed during protected baseline recovery")
            return reference
    candidate = directory / ("candidate-" + secrets.token_hex(16))
    baseline = candidate / "baselines"
    policies = workflow.read_policy(value)
    guard = lambda item: workflow.state.guard_excluded_paths(Path(item).absolute(), policies, pinned=bool(policies))
    guard(candidate)
    guard(baseline)
    with workflow.state.open_directory(baseline, create=True):
        pass
    record = expected_record(contract, value, repo, phase_id, source, paths, candidate, workflow=workflow)
    root = Path(source["repo_path"])
    for relative, expected in record["states"].items():
        if deadline is not None and datetime.now(timezone.utc) >= deadline:
            raise TimeoutError("Run deadline reached during protected baseline preservation")
        if expected == workflow.state.MISSING:
            target = baseline / relative
            marker = workflow.state.baseline_marker_directory(baseline) / (workflow.state.digest(relative) + ".json")
            guard((root / relative).parent)
            guard(target.parent)
            guard(marker)
            workflow.require(workflow.state.file_state(root / relative, pinned=True) == workflow.state.MISSING,
                             "Protected missing source appeared during preservation")
            workflow.state.write_once(marker, {"path": relative, "state": expected}, pinned=True)
        else:
            base.stage_baseline(root, baseline, relative, expected, state=workflow.state, guard=guard, deadline=deadline)
    current = inventory_access.capture(root, contract.parent, value, repo, workflow=workflow, deadline=deadline)
    workflow.require(workflow.state.same_source(source, current, workflow.repo_read_excludes(value, repo)),
                     "Git source changed during protected baseline preservation")
    path = candidate / "baselines.json"
    guard(path)
    journal.publish(path, record, policy_contract=str(contract))
    reference = {"path": str(path), "sha256": workflow.guarded_sha(path, value)}
    verify(reference, contract, value, repo, phase_id, source, paths, workflow=workflow, deadline=deadline)
    return reference
