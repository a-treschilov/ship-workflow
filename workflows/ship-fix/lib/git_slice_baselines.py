"""Preserve pre-run Git files that an approved slice may edit."""

import importlib.util
from datetime import datetime, timezone
from pathlib import Path
import secrets

_spec = importlib.util.spec_from_file_location("ship_git_baseline_inventory", Path(__file__).with_name("non_git_inventory.py"))
base = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(base)


def selected(source, patterns, names, excludes, *, workflow, deadline=None):
    """Select only existing regular files and symlinks in approved write scopes."""
    workflow.require(isinstance(source, dict) and isinstance(source.get("files"), dict), "Invalid Git baseline source")
    result = []
    for path, state in source["files"].items():
        if deadline is not None and datetime.now(timezone.utc) >= deadline:
            raise TimeoutError("Run deadline reached during baseline selection")
        workflow.state.relative_path(path)
        if names.excluded(path, include_ancestors=True) or names.intersects(path, [*workflow.state.DEFAULT_EXCLUDES, *excludes]):
            continue
        if not workflow.in_scope(path, patterns, names) or state == workflow.state.MISSING:
            continue
        workflow.require(isinstance(state, dict) and state.get("kind") in {"file", "symlink"},
                         "Unsupported source type in Git slice write scope")
        result.append(path)
    return sorted(result)


def prepare(contract_path, value, repo, descriptor, genesis_path, genesis_sha, *, workflow, journal, deadline=None):
    """Stage a private candidate, then seal it only after the source remains stable."""
    contract = Path(contract_path)
    run = workflow.guarded_resolve(contract.parent.absolute(), value)
    workflow.require(workflow.guarded_sha(genesis_path, value) == genesis_sha, "Git slice initialization changed")
    genesis = workflow.guarded_load(genesis_path, value)
    workflow.require(genesis == workflow.slice_source_scope_record(contract, value, repo, descriptor),
                     "Git slice source changed before baseline preservation")
    schedule, _ = workflow.checked_slice_schedule(value, repo, value["slice_schedules"][repo]["path"])
    patterns = [pattern for item in schedule["slices"] for pattern in item["write_scope"]]
    names = workflow.source_names(value, repo)
    paths = selected(genesis["source"], patterns, names, descriptor["excludes"], workflow=workflow, deadline=deadline)
    candidate = run / "git-slice-baselines" / ("candidate-" + secrets.token_hex(16))
    directory = candidate / "baselines"
    policies = workflow.read_policy(value)
    guard = lambda item: workflow.state.guard_excluded_paths(Path(item).absolute(), policies, pinned=bool(policies))
    for item in (candidate, directory):
        guard(item)
    with workflow.state.open_directory(directory, create=True):
        pass
    root = Path(genesis["source"]["repo_path"])
    for path in paths:
        if deadline is not None and datetime.now(timezone.utc) >= deadline:
            raise TimeoutError("Run deadline reached during baseline preservation")
        guard(root / path)
        base.stage_baseline(root, directory, path, genesis["source"]["files"][path], state=workflow.state,
                            guard=guard, deadline=deadline)
    workflow.require(genesis == workflow.slice_source_scope_record(contract, value, repo, descriptor),
                     "Git slice source changed during baseline preservation")
    record = {"schema_version": 1, "kind": "git-slice-baselines-v1", "run_id": value["run_id"], "repo": repo,
              "contract_sha256": workflow.guarded_sha(contract, value), "genesis_path": str(genesis_path),
              "genesis_sha256": genesis_sha, "paths": paths, "baseline_dir": str(directory)}
    path = candidate / "baselines.json"
    guard(path)
    journal.publish(path, record, policy_contract=str(contract))
    return {"path": str(path), "sha256": workflow.guarded_sha(path, value), "baseline_dir": str(directory), "record": record}


def validate(contract_path, value, repo, descriptor, genesis_path, genesis_sha, path, expected_sha, *, workflow, current=False,
             verify_contents=True, verify_scope=None, deadline=None):
    """Audit the full set of preserved baselines without trusting mutable source files."""
    import json
    import re

    contract, path = Path(contract_path), Path(path)
    run = workflow.guarded_resolve(contract.parent.absolute(), value)
    workflow.require(path.is_absolute() and path.name == "baselines.json" and path.parent.parent == run / "git-slice-baselines"
                     and re.fullmatch(r"candidate-[0-9a-f]{32}", path.parent.name) is not None,
                     "Invalid Git baseline candidate path")
    workflow.guard_path(path, value)
    workflow.require(workflow.guarded_sha(path, value) == expected_sha and workflow.guarded_sha(genesis_path, value) == genesis_sha,
                     "Git baseline evidence changed")
    record = workflow.guarded_load(path, value)
    genesis = workflow.guarded_load(genesis_path, value)
    workflow.require(isinstance(genesis, dict), "Invalid Git slice initialization")
    workflow.validate_slice_source_scope(str(contract), value, repo, descriptor, str(genesis_path), genesis.get("source"),
                                         current=False)
    schedule, _ = workflow.checked_slice_schedule(value, repo, value["slice_schedules"][repo]["path"])
    patterns = [pattern for item in schedule["slices"] for pattern in item["write_scope"]]
    names = workflow.source_names(value, repo)
    paths = selected(genesis["source"], patterns, names, descriptor["excludes"], workflow=workflow, deadline=deadline)
    directory = path.parent / "baselines"
    expected = {"schema_version": 1, "kind": "git-slice-baselines-v1", "run_id": value["run_id"], "repo": repo,
                "contract_sha256": workflow.guarded_sha(contract, value), "genesis_path": str(genesis_path),
                "genesis_sha256": genesis_sha, "paths": paths, "baseline_dir": str(directory)}
    workflow.require(record == expected, "Git baseline candidate differs from the approved slice source")
    policies = workflow.read_policy(value)
    guard = lambda item: workflow.state.guard_excluded_paths(Path(item).absolute(), policies, pinned=bool(policies))
    verified_paths = (paths if verify_scope is None else [item for item in paths if workflow.in_scope(item, verify_scope, names)])
    for relative in verified_paths if verify_contents else ():
        if deadline is not None and datetime.now(timezone.utc) >= deadline:
            raise TimeoutError("Run deadline reached during baseline verification")
        wanted = genesis["source"]["files"][relative]
        marker = workflow.state.baseline_marker_directory(directory) / (workflow.state.digest(relative) + ".json")
        target = directory / relative
        guard(marker)
        guard(target.parent)
        guard(target)
        payload = json.loads(workflow.state.capture_bytes(marker))
        actual = base.entry_state(target, workflow.state.capture_lstat(target), state=workflow.state, deadline=deadline)
        workflow.require(payload == {"path": relative, "state": wanted} and actual == wanted,
                         "Git slice baseline changed")
    if current:
        workflow.require(genesis == workflow.slice_source_scope_record(contract, value, repo, descriptor),
                         "Git slice source changed after baseline preservation")
    return {"path": str(path), "sha256": expected_sha, "baseline_dir": str(directory), "record": record}


def prepare_or_reuse(contract_path, value, repo, descriptor, genesis_path, genesis_sha, *, workflow, journal, deadline=None):
    """Rejoin a sealed candidate on restart without rewriting existing history."""
    import os
    import re

    contract = Path(contract_path)
    run = workflow.guarded_resolve(contract.parent.absolute(), value)
    directory = run / "git-slice-baselines"
    workflow.guard_path(directory, value)
    try:
        with workflow.state.open_directory(directory) as fd:
            entries = sorted(os.listdir(fd))
    except FileNotFoundError:
        entries = []
    for name in entries:
        if deadline is not None and datetime.now(timezone.utc) >= deadline:
            raise TimeoutError("Run deadline reached during candidate recovery")
        if re.fullmatch(r"candidate-[0-9a-f]{32}", name) is None:
            continue
        candidate = directory / name / "baselines.json"
        workflow.guard_path(candidate, value)
        if not workflow.guarded_exists(candidate, value):
            continue
        record = workflow.guarded_load(candidate, value)
        if (isinstance(record, dict) and record.get("genesis_path") == str(genesis_path)
                and record.get("genesis_sha256") == genesis_sha):
            return validate(contract, value, repo, descriptor, genesis_path, genesis_sha, candidate,
                            workflow.guarded_sha(candidate, value), workflow=workflow, current=True, deadline=deadline)
    return prepare(contract, value, repo, descriptor, genesis_path, genesis_sha,
                   workflow=workflow, journal=journal, deadline=deadline)
