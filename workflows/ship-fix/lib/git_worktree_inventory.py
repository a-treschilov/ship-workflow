"""Capture the permitted Git worktree, including ignored files, before author dispatch."""

import importlib.util
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat


def load(name):
    spec = importlib.util.spec_from_file_location("ship_git_worktree_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


base = load("non_git_inventory")
walk = base.inventory_walk


def capture(root, run, value, repo, *, workflow, deadline=None):
    return walk.capture(root, run, value, repo, workflow=workflow, entry_state=base.entry_state,
                        reserved_directories=base.reserved_workflow_directories, git=True, deadline=deadline)


def validate_manifest(snapshot, *, state):
    state.require(isinstance(snapshot, dict) and set(snapshot) == {"repo_path", "head", "files", "fingerprint"}
                  and isinstance(snapshot.get("files"), dict) and isinstance(snapshot.get("repo_path"), str)
                  and Path(snapshot["repo_path"]).is_absolute()
                  and (snapshot.get("head") is None or isinstance(snapshot["head"], str)
                       and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", snapshot["head"]) is not None)
                  and snapshot.get("fingerprint") == state.digest({key: snapshot[key] for key in ("repo_path", "head", "files")}),
                  "Invalid Git inventory")


def require_scoped_projection(full, scoped, *, state, read_excludes=()):
    validate_manifest(full, state=state)
    state.require(isinstance(scoped, dict) and isinstance(scoped.get("files"), dict)
                  and scoped.get("repo_path") == full["repo_path"] and scoped.get("head") == full["head"],
                  "Scoped source does not belong to the Git inventory")
    names = state.PathNames(full["repo_path"], read_excludes)
    complete, selected = names.files(full["files"]), names.files(scoped["files"])
    state.require(all(complete.get(path, state.MISSING) == item for path, item in selected.items()),
                  "Scoped source differs from the full Git observation")


def unowned_changes(before, after, scope, *, state, read_excludes=()):
    validate_manifest(before, state=state)
    validate_manifest(after, state=state)
    state.require(before["repo_path"] == after["repo_path"] and before["head"] == after["head"],
                  "Git inventory repository or HEAD changed")
    names = state.PathNames(before["repo_path"], read_excludes)
    return sorted(names.changed(before, after, missing=state.MISSING) - names.keys(scope))


def classify_unowned(before, after, scope, scoped, *, state, read_excludes=()):
    """Keep Git-invisible work protected without treating it as certified source."""
    require_scoped_projection(after, scoped, state=state, read_excludes=read_excludes)
    unowned = unowned_changes(before, after, scope, state=state, read_excludes=read_excludes)
    names = state.PathNames(before["repo_path"], read_excludes)
    visible = names.keys(scoped["files"])
    return ([path for path in unowned if names.key(path) in visible],
            [path for path in unowned if names.key(path) not in visible])


def reserved_excludes(root, run, value, repo, *, workflow):
    state = workflow.state
    policies = workflow.read_policy(value)
    root = state.guard_excluded_paths(Path(root).absolute(), policies, pinned=bool(policies))
    if not policies:
        root = root.resolve()
    names = state.PathNames(root, value.get("read_excludes", {}).get(repo, []), pinned=True)
    tables = state.policy_tables(policies, pinned=True)
    result = []
    for path in sorted(base.reserved_workflow_directories(run)):
        if not path.is_relative_to(root) or path == root:
            continue
        relative = path.relative_to(root).as_posix()
        if names.excluded(relative):
            continue
        try:
            state.check_path_exclusions(path, tables)
            parent = state.capture_lstat(path.parent)
            if not stat.S_ISDIR(parent.st_mode):
                continue
            with state.open_directory(path.parent) as descriptor:
                info = os.stat(path.name, dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except ValueError as error:
            if str(error) == "Path intersects read_excludes":
                continue
            raise
        if stat.S_ISDIR(info.st_mode):
            result.append(relative)
    return sorted(result)


def prepare_candidate(root, run, value, repo, *, workflow, journal, deadline=None):
    state = workflow.state
    policies = workflow.read_policy(value)
    guard = lambda item: state.guard_excluded_paths(Path(item).absolute(), policies, pinned=bool(policies))
    run, contract = guard(run), guard(value["_contract_path"])
    if not policies:
        run, contract = run.resolve(), contract.resolve()
    state.require(run == contract.parent, "Git inventory must belong to its contract run")
    before = capture(root, run, value, repo, workflow=workflow, deadline=deadline)
    exclusions = reserved_excludes(root, run, value, repo, workflow=workflow)
    candidate = run / "git-inventory-candidates" / ("candidate-" + secrets.token_hex(16))
    directory = candidate / "baselines"
    guard(candidate)
    guard(directory)
    with state.open_directory(directory, create=True):
        pass
    base.baseline_io.stage_all(before, directory, state=state, guard=guard, stage_baseline=base.stage_baseline, deadline=deadline)
    state.require(capture(root, run, value, repo, workflow=workflow, deadline=deadline) == before,
                  "Git source changed during baseline preservation")
    state.require(reserved_excludes(root, run, value, repo, workflow=workflow) == exclusions,
                  "Reserved Git history paths changed during baseline preservation")
    record = {"schema_version": 1, "kind": "git-worktree-v1", "run_id": value["run_id"], "repo": repo,
              "contract_sha256": workflow.guarded_sha(value["_contract_path"], value),
              "source": before, "baseline_dir": str(directory), "reserved_excludes": exclusions}
    path = candidate / "inventory.json"
    guard(path)
    journal.publish(path, record, policy_contract=value["_contract_path"])
    return {"inventory_path": str(path), "inventory_sha256": journal.file_sha256(path),
            "baseline_dir": str(directory), "source": before, "reserved_excludes": exclusions}


def validate_candidate(path, run, value, repo, *, workflow, journal, current=False, deadline=None, verify_contents=True):
    state = workflow.state
    policies = workflow.read_policy(value)
    guard = lambda item: state.guard_excluded_paths(Path(item).absolute(), policies, pinned=bool(policies))
    run, contract, path = guard(run), guard(value["_contract_path"]), Path(path)
    if not policies:
        run, contract = run.resolve(), contract.resolve()
    state.require(run == contract.parent and path.is_absolute() and path.name == "inventory.json"
                  and path.parent.parent == run / "git-inventory-candidates"
                  and re.fullmatch(r"candidate-[0-9a-f]{32}", path.parent.name) is not None,
                  "Invalid Git inventory candidate path")
    guard(path)
    record, digest = journal.read(path)
    raw = state.capture_bytes(path)
    state.require(hashlib.sha256(raw).hexdigest() == digest
                  and raw == (json.dumps(record, sort_keys=True, ensure_ascii=True) + "\n").encode(),
                  "Git inventory record is not canonical")
    expected_keys = {"schema_version", "kind", "run_id", "repo", "contract_sha256", "source", "baseline_dir", "reserved_excludes"}
    state.require(isinstance(record, dict) and set(record) == expected_keys and record.get("schema_version") == 1
                  and record.get("kind") == "git-worktree-v1" and record.get("run_id") == value["run_id"]
                  and record.get("repo") == repo and record.get("contract_sha256") == workflow.guarded_sha(contract, value)
                  and record.get("baseline_dir") == str(path.parent / "baselines"), "Invalid Git inventory candidate binding")
    source = record.get("source")
    validate_manifest(source, state=state)
    root = guard(value["repo_paths"][repo])
    if not policies:
        root = root.resolve()
    state.require(source["repo_path"] == str(root), "Git inventory belongs to another repository")
    exclusions = record.get("reserved_excludes")
    allowed = sorted(path.relative_to(root).as_posix() for path in base.reserved_workflow_directories(run)
                     if path.is_relative_to(root) and path != root)
    state.require(isinstance(exclusions, list) and all(isinstance(item, str) and item in allowed for item in exclusions)
                  and exclusions == sorted(set(exclusions)),
                  "Invalid reserved Git history exclusions")
    names = state.PathNames(root, value.get("read_excludes", {}).get(repo, []), pinned=True)
    for excluded in exclusions:
        item = names.files(source["files"]).get(names.key(excluded))
        state.require(item is None, "Reserved Git history exclusion hides a source entry")
    baseline = path.parent / "baselines"
    if verify_contents:
        base.baseline_io.verify_all(source, baseline, state=state, guard=guard, entry_state=base.entry_state,
                                    policies=policies, label="Git", deadline=deadline)
    if current:
        state.require(capture(root, run, value, repo, workflow=workflow, deadline=deadline) == source,
                      "Git repository changed after inventory")
        state.require(reserved_excludes(root, run, value, repo, workflow=workflow) == exclusions,
                      "Reserved Git history paths changed after inventory")
    return {"inventory_path": str(path), "inventory_sha256": digest, "baseline_dir": str(baseline), "source": source,
            "reserved_excludes": exclusions}


def prepare_or_reuse(root, run, value, repo, *, workflow, journal, deadline=None):
    run = Path(run).absolute()
    policies = workflow.read_policy(value)
    run = workflow.state.guard_excluded_paths(run, policies, pinned=bool(policies))
    if not policies:
        run = run.resolve()
    source = capture(root, run, value, repo, workflow=workflow, deadline=deadline)
    exclusions = reserved_excludes(root, run, value, repo, workflow=workflow)
    directory = run / "git-inventory-candidates"
    workflow.state.guard_excluded_paths(directory, policies, pinned=bool(policies))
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
        path = directory / name / "inventory.json"
        workflow.state.guard_excluded_paths(path, policies, pinned=bool(policies))
        if not workflow.state.guarded_exists(path, policies):
            continue
        record, _ = journal.read(path)
        if (isinstance(record, dict) and record.get("source") == source and record.get("repo") == repo
                and record.get("reserved_excludes") == exclusions):
            return validate_candidate(path, run, value, repo, workflow=workflow, journal=journal, current=True, deadline=deadline)
    return prepare_candidate(root, run, value, repo, workflow=workflow, journal=journal, deadline=deadline)
