"""Capture a stable inventory of permitted non-Git repository entries."""

from datetime import datetime, timezone
import importlib.util
import hashlib
import json
import os
import re
from pathlib import Path
import stat

_spec = importlib.util.spec_from_file_location("ship_inventory_baselines", Path(__file__).with_name("inventory_baselines.py"))
baseline_io = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(baseline_io)
_spec = importlib.util.spec_from_file_location("ship_inventory_walk", Path(__file__).with_name("worktree_inventory.py"))
inventory_walk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(inventory_walk)


entry_state = baseline_io.entry_state


def reserved_workflow_directories(run):
    run = Path(run)
    if run.parent.name not in {".ship-runs", ".fix-runs"} or run.parent.parent.name != "plans":
        return set()
    plans = run.parent.parent
    return {plans / name for name in (".ship-runs", ".fix-runs", ".bootstrap-operations", ".proposal-operations")}


def capture(root, run, value, repo, *, workflow, deadline=None):
    """Snapshot readable entries without entering excluded paths or the active run."""
    return inventory_walk.capture(root, run, value, repo, workflow=workflow, entry_state=entry_state,
                                  reserved_directories=reserved_workflow_directories, git=False, deadline=deadline)


def validate_manifest(snapshot, *, state):
    state.require(isinstance(snapshot, dict) and set(snapshot) == {"repo_path", "head", "files", "fingerprint"}
                  and isinstance(snapshot.get("files"), dict) and snapshot.get("head") is None
                  and isinstance(snapshot.get("repo_path"), str) and Path(snapshot["repo_path"]).is_absolute()
                  and snapshot.get("fingerprint") == state.digest({key: snapshot[key] for key in ("repo_path", "head", "files")}),
                  "Invalid non-Git inventory")


def unowned_changes(before, after, scope, *, state, read_excludes=()):
    """Find changed paths not represented in the current touched scope."""
    validate_manifest(before, state=state)
    validate_manifest(after, state=state)
    state.require(before["repo_path"] == after["repo_path"], "Non-Git inventory belongs to another repository")
    names = state.PathNames(before["repo_path"], read_excludes)
    return sorted(names.changed(before, after, missing=state.MISSING) - names.keys(scope))



def stage_baseline(root, directory, path, expected, *, state, guard, deadline=None):
    """Stream one source entry into private staging without following symlinks."""
    source, target = root / path, directory / path
    guard(source.parent)
    guard(target.parent)
    info = state.capture_lstat(source)
    marker = state.baseline_marker_directory(directory) / (state.digest(path) + ".json")
    guard(marker)
    if expected.get("kind") == "special":
        state.require(entry_state(source, info, state=state, deadline=deadline) == expected,
                      "Special inventory entry changed before preservation")
        state.write_once(marker, {"path": path, "state": expected}, pinned=True)
        return
    if expected.get("kind") == "symlink":
        state.require(stat.S_ISLNK(info.st_mode), "Inventory source changed before baseline preservation")
        link = state.capture_readlink(source)
        state.require(link == expected.get("target"), "Inventory source changed before baseline preservation")
        with state.open_directory(target.parent, create=True) as parent:
            os.symlink(link, target.name, dir_fd=parent)
    else:
        state.require(expected.get("kind") == "file" and stat.S_ISREG(info.st_mode),
                      "Inventory source changed before baseline preservation")
        digest = hashlib.sha256()
        with state.capture_open(source, expected=info) as reader, state.open_directory(target.parent, create=True) as parent:
            fd = os.open(target.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
            with os.fdopen(fd, "wb") as writer:
                while True:
                    if deadline is not None and datetime.now(timezone.utc) >= deadline:
                        raise TimeoutError("Run deadline reached during baseline preservation")
                    block = reader.read(1024 * 1024)
                    if not block:
                        break
                    digest.update(block)
                    writer.write(block)
                final = os.fstat(reader.fileno())
                state.require((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                              == (final.st_dev, final.st_ino, final.st_size, final.st_mtime_ns, final.st_ctime_ns)
                              and digest.hexdigest() == expected.get("sha256")
                              and (stat.S_IMODE(info.st_mode) & 0o111) == expected.get("execute_bits"),
                              "Inventory source changed before baseline preservation")
                os.fchmod(writer.fileno(), stat.S_IMODE(info.st_mode))
                writer.flush()
                os.fsync(writer.fileno())
    target_info = state.capture_lstat(target)
    state.require(entry_state(target, target_info, state=state, deadline=deadline) == expected,
                  "Staged inventory baseline differs")
    state.write_once(marker, {"path": path, "state": expected}, pinned=True)


def prepare_candidate(root, run, value, repo, *, workflow, journal, deadline=None):
    """Prepare a disposable full baseline, publishing evidence only after a stable capture."""
    import secrets

    state = workflow.state
    run = Path(run)
    policies = workflow.read_policy(value)
    if not policies:
        run = run.resolve()
    run = state.guard_excluded_paths(run, policies, pinned=bool(policies))
    contract = state.guard_excluded_paths(Path(value["_contract_path"]), policies, pinned=bool(policies))
    if not policies:
        contract = contract.resolve()
    state.require(run == contract.parent, "Non-Git inventory must belong to its contract run")
    before = capture(root, run, value, repo, workflow=workflow, deadline=deadline)
    root = Path(before["repo_path"])
    candidate = run / "inventory-candidates" / ("candidate-" + secrets.token_hex(16))
    directory = candidate / "baselines"
    guard = lambda path: state.guard_excluded_paths(Path(path).absolute(), policies, pinned=bool(policies))
    for path in (candidate, directory):
        guard(path)
    with state.open_directory(directory, create=True):
        pass
    baseline_io.stage_all(before, directory, state=state, guard=guard, stage_baseline=stage_baseline, deadline=deadline)
    after = capture(root, run, value, repo, workflow=workflow, deadline=deadline)
    state.require(after == before, "Non-Git source changed during baseline preservation")
    record = {"schema_version": 1, "run_id": value["run_id"], "repo": repo,
              "contract_sha256": workflow.guarded_sha(value["_contract_path"], value),
              "source": before, "baseline_dir": str(directory)}
    path = candidate / "inventory.json"
    guard(path)
    journal.publish(path, record, policy_contract=value["_contract_path"])
    return {"inventory_path": str(path), "inventory_sha256": journal.file_sha256(path),
            "baseline_dir": str(directory), "source": before}


def validate_candidate(path, run, value, repo, *, workflow, journal, current=False, deadline=None):
    """Verify a candidate and its first-touch copies without following their symlinks."""
    state = workflow.state
    run, path = Path(run), Path(path)
    policies = workflow.read_policy(value)
    if not policies:
        run = run.resolve()
    contract = state.guard_excluded_paths(Path(value["_contract_path"]), policies, pinned=bool(policies))
    if not policies:
        contract = contract.resolve()
    state.require(run == contract.parent, "Non-Git inventory must belong to its contract run")
    state.require(path.is_absolute() and path.name == "inventory.json"
                  and path.parent.parent == run / "inventory-candidates"
                  and re.fullmatch(r"candidate-[0-9a-f]{32}", path.parent.name) is not None,
                  "Invalid non-Git inventory candidate path")
    guard = lambda item: state.guard_excluded_paths(Path(item).absolute(), policies, pinned=bool(policies))
    guard(path)
    record, digest = journal.read(path)
    raw = state.capture_bytes(path)
    state.require(hashlib.sha256(raw).hexdigest() == digest
                  and raw == (json.dumps(record, sort_keys=True, ensure_ascii=True) + "\n").encode(),
                  "Non-Git inventory record is not canonical")
    expected_keys = {"schema_version", "run_id", "repo", "contract_sha256", "source", "baseline_dir"}
    state.require(isinstance(record, dict) and set(record) == expected_keys
                  and type(record.get("schema_version")) is int and record["schema_version"] == 1
                  and record.get("run_id") == value["run_id"] and record.get("repo") == repo
                  and record.get("contract_sha256") == workflow.guarded_sha(value["_contract_path"], value)
                  and record.get("baseline_dir") == str(path.parent / "baselines"),
                  "Invalid non-Git inventory candidate binding")
    source = record.get("source")
    root = state.guard_excluded_paths(Path(value["repo_paths"][repo]), policies, pinned=bool(policies))
    if not policies:
        root = root.resolve()
    state.require(isinstance(source, dict) and set(source) == {"repo_path", "head", "files", "fingerprint"}
                  and isinstance(source.get("files"), dict) and source.get("head") is None
                  and source.get("repo_path") == str(root)
                  and source.get("fingerprint") == state.digest({key: source[key] for key in ("repo_path", "head", "files")}),
                  "Invalid non-Git inventory source")
    baseline = Path(record["baseline_dir"])
    baseline_io.verify_all(source, baseline, state=state, guard=guard, entry_state=entry_state, policies=policies,
                           label="Non-Git", deadline=deadline)
    if current:
        state.require(capture(source["repo_path"], run, value, repo, workflow=workflow, deadline=deadline) == source,
                      "Non-Git repository changed after inventory")
    return {"inventory_path": str(path), "inventory_sha256": digest,
            "baseline_dir": str(baseline), "source": source}


def require_initial_baseline(snapshot, path, record, *, state, read_excludes=()):
    """Reject first-touch records that do not match the complete initial inventory."""
    validate_manifest(snapshot, state=state)
    state.relative_path(path)
    names = state.PathNames(snapshot["repo_path"], read_excludes)
    expected = names.files(snapshot["files"]).get(names.key(path), state.MISSING)
    state.require(isinstance(record, dict) and isinstance(record.get("path"), str)
                  and names.key(record["path"]) == names.key(path) and record.get("state") == expected,
                  "First-touch baseline differs from the complete initial inventory")
    return expected


def prepare_or_reuse(root, run, value, repo, *, workflow, journal, deadline=None):
    """Rejoin a stable candidate or preserve a new candidate after source drift."""
    state = workflow.state
    run = Path(run)
    policies = workflow.read_policy(value)
    if not policies:
        run = run.resolve()
    run = state.guard_excluded_paths(run, policies, pinned=bool(policies))
    contract = state.guard_excluded_paths(Path(value["_contract_path"]), policies, pinned=bool(policies))
    if not policies:
        contract = contract.resolve()
    state.require(run == contract.parent, "Non-Git inventory must belong to its contract run")
    source = capture(root, run, value, repo, workflow=workflow, deadline=deadline)
    directory = run / "inventory-candidates"
    state.guard_excluded_paths(directory, policies, pinned=bool(policies))
    try:
        with state.open_directory(directory) as descriptor:
            entries = sorted(os.listdir(descriptor))
    except FileNotFoundError:
        entries = []
    for name in entries:
        if deadline is not None and datetime.now(timezone.utc) >= deadline:
            raise TimeoutError("Run deadline reached during candidate recovery")
        if re.fullmatch(r"candidate-[0-9a-f]{32}", name) is None:
            continue
        candidate = directory / name / "inventory.json"
        state.guard_excluded_paths(candidate, policies, pinned=bool(policies))
        if not state.guarded_exists(candidate, policies):
            continue
        record, _ = journal.read(candidate)
        if isinstance(record, dict) and record.get("source") == source:
            return validate_candidate(candidate, run, value, repo, workflow=workflow, journal=journal, deadline=deadline)
    return prepare_candidate(root, run, value, repo, workflow=workflow, journal=journal, deadline=deadline)


def require_scoped_projection(full, scoped, *, state, read_excludes=()):
    """Ensure an enumerated source capture agrees with the full observation."""
    validate_manifest(full, state=state)
    state.require(isinstance(scoped, dict) and isinstance(scoped.get("files"), dict)
                  and scoped.get("repo_path") == full["repo_path"] and scoped.get("head") is None,
                  "Scoped source does not belong to the non-Git inventory")
    names = state.PathNames(full["repo_path"], read_excludes)
    complete, selected = names.files(full["files"]), names.files(scoped["files"])
    state.require(all(complete.get(path, state.MISSING) == item for path, item in selected.items()),
                  "Scoped source differs from the full non-Git observation")
