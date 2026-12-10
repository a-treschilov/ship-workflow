"""Publish reviewed index changes without discarding a concurrent file version."""

import hashlib
import json
import os
from pathlib import Path
import re
import stat


def key_for(path):
    return hashlib.sha256(path.encode("utf-8")).hexdigest()


def marker_names(root, transaction_sha, path):
    stem = transaction_sha[:32] + "-" + key_for(path)
    return root / "archive" / ("index-swap-" + stem + ".json"), root / "archive" / ("index-done-" + stem + ".json")


def marker_files(root, transaction_sha, path, value, *, workflow):
    legacy, _ = marker_names(root, transaction_sha, path)
    pattern = re.compile(re.escape(legacy.stem) + r"-[0-9a-f]{32}\.json")
    return [legacy.parent / name for name in workflow.guarded_names(legacy.parent, value)
            if name == legacy.name or pattern.fullmatch(name)]


def source_identity(info):
    return {"device": info.st_dev, "inode": info.st_ino, "size": info.st_size,
            "mtime_ns": info.st_mtime_ns, "ctime_ns": info.st_ctime_ns, "mode": stat.S_IMODE(info.st_mode)}


def matches_original(info, identity, *, historical=False):
    if info is None or not stat.S_ISREG(info.st_mode):
        return False
    keys = ("device", "inode", "size", "mtime_ns", "mode") if historical else (
        "device", "inode", "size", "mtime_ns", "ctime_ns", "mode")
    actual = source_identity(info)
    return all(actual[key] == identity.get(key) for key in keys)


def read(path, value, *, workflow, journal):
    workflow.guard_path(path, value)
    return journal.read(path)


def validate_marker(marker, contract, value, transaction_sha, row, *, workflow, access):
    root = Path(contract).parent
    path = Path(row["path"])
    fields = {"schema_version", "run_id", "transaction_sha256", "path", "before_sha256", "after_sha256", "mode",
              "nonce", "temporary_path", "staged_device", "staged_inode", "original", "preferred_backup"}
    workflow.require(isinstance(marker, dict) and set(marker) == fields and type(marker.get("schema_version")) is int
                     and marker["schema_version"] == 1 and marker.get("run_id") == value["run_id"]
                     and marker.get("transaction_sha256") == transaction_sha and marker.get("path") == str(path)
                     and marker.get("before_sha256") == row["before_sha256"] and marker.get("after_sha256") == row["after_sha256"]
                     and marker.get("mode") == row["mode"] and isinstance(marker.get("nonce"), str)
                     and len(marker["nonce"]) == 32 and all(c in "0123456789abcdef" for c in marker["nonce"])
                     and type(marker.get("staged_device")) is int and type(marker.get("staged_inode")) is int
                     and isinstance(marker.get("original"), dict), "Invalid archive index swap marker")
    nonce = marker["nonce"]
    allowed = {str(candidate) for candidate in access.temporary_paths(path.parent, "ship-index-", nonce)}
    backup = root / "archive" / ("index-original-" + key_for(str(path)) + "-" + nonce + ".bin")
    workflow.require(isinstance(marker.get("temporary_path"), str) and marker["temporary_path"] in allowed
                     and marker.get("preferred_backup") in {marker["temporary_path"], str(backup)}
                     and set(marker["original"]) == {"device", "inode", "size", "mtime_ns", "ctime_ns", "mode"}
                     and all(type(item) is int and item >= 0 for item in marker["original"].values())
                     and marker["original"]["mode"] == row["mode"], "Invalid archive index swap binding")
    return Path(marker["temporary_path"]), Path(marker["preferred_backup"])


def validate_done(done, contract, value, transaction_sha, row, *, workflow, journal, access, deadline=None,
                  require_current=True):
    legacy, done_path = marker_names(Path(contract).parent, transaction_sha, row["path"])
    fields = {"schema_version", "run_id", "transaction_sha256", "path", "before_sha256", "after_sha256", "mode",
              "kind", "swap_path", "swap_sha256", "backup_path", "backup_sha256"}
    workflow.require(isinstance(done, dict) and set(done) == fields and type(done.get("schema_version")) is int
                     and done["schema_version"] == 1 and done.get("run_id") == value["run_id"]
                     and done.get("transaction_sha256") == transaction_sha and done.get("path") == row["path"]
                     and done.get("before_sha256") == row["before_sha256"] and done.get("after_sha256") == row["after_sha256"]
                     and done.get("mode") == row["mode"] and done.get("backup_sha256") == row["before_sha256"],
                     "Invalid completed archive index record")
    if done.get("kind") == "observed":
        workflow.require(done.get("swap_path") is None and done.get("swap_sha256") is None
                         and done.get("backup_path") == row["baseline_path"], "Invalid observed archive index record")
    else:
        workflow.require(done.get("kind") == "swapped" and isinstance(done.get("swap_path"), str)
                         and Path(done["swap_path"]).parent == legacy.parent,
                         "Invalid swapped archive index record")
        swap_path = Path(done["swap_path"])
        marker, marker_sha = read(swap_path, value, workflow=workflow, journal=journal)
        temporary, preferred = validate_marker(marker, contract, value, transaction_sha, row, workflow=workflow, access=access)
        workflow.require(swap_path in {legacy, legacy.with_name(legacy.stem + "-" + marker["nonce"] + ".json")},
                         "Archive index swap marker name does not bind its nonce")
        workflow.require(done.get("swap_sha256") == marker_sha and done.get("backup_path") in {str(temporary), str(preferred)},
                         "Archive index backup differs from its swap")
        backup = Path(done["backup_path"])
        workflow.guard_path(backup, value)
        info = workflow.state.capture_lstat(backup)
        workflow.require(matches_original(info, marker["original"], historical=True), "Archive index original identity changed")
    workflow.guard_path(done["backup_path"], value)
    workflow.require(access.pinned_sha(done["backup_path"], state=workflow.state, deadline=deadline) == row["before_sha256"],
                     "Preserved archive index original changed")
    if require_current:
        workflow.require(access.pinned_sha(row["path"], state=workflow.state, deadline=deadline) == row["after_sha256"],
                         "Archive index changed after publication")
    return str(done_path)


def publish_done(done_path, done, contract, value, *, workflow, journal):
    workflow.guard_path(done_path, value)
    try:
        journal.publish(done_path, done, policy_contract=str(contract))
    except FileExistsError:
        existing, _ = journal.read(done_path)
        workflow.require(existing == done, "Archive index completion record differs")


def apply(row, contract, value, transaction_sha, *, workflow, journal, eligible_path, deadline, access):
    """Use a journaled atomic swap and retain the actual previous file version."""
    state = workflow.state
    root, path = Path(contract).parent, Path(row["path"])
    legacy_swap, done_path = marker_names(root, transaction_sha, str(path))
    for candidate in (path, legacy_swap, done_path):
        workflow.guard_path(candidate, value)
    if workflow.guarded_exists(done_path, value):
        done, _ = read(done_path, value, workflow=workflow, journal=journal)
        return validate_done(done, contract, value, transaction_sha, row, workflow=workflow, journal=journal,
                             access=access, deadline=deadline)
    with state.open_directory(path.parent) as directory:
        current = access.stat_at(directory, path.name)
        workflow.require(current is not None and stat.S_ISREG(current.st_mode), "Archive index is missing or not regular")
        current_sha = access.pinned_sha(path, state=state, deadline=deadline)
        active, pending = [], []
        markers = marker_files(root, transaction_sha, str(path), value, workflow=workflow)
        for marker_path in markers:
            old, old_sha = read(marker_path, value, workflow=workflow, journal=journal)
            temporary, preferred = validate_marker(old, contract, value, transaction_sha, row, workflow=workflow, access=access)
            workflow.require(marker_path in {legacy_swap, legacy_swap.with_name(legacy_swap.stem + "-" + old["nonce"] + ".json")},
                             "Archive index swap marker name does not bind its nonce")
            try:
                workflow.guard_path(temporary, value)
                if not eligible_path(temporary):
                    continue
            except ValueError as error:
                if str(error) == "Path intersects read_excludes":
                    continue
                raise
            candidate = access.stat_at(directory, temporary.name)
            staged = (old["staged_device"], old["staged_inode"])
            if (current.st_dev, current.st_ino) == staged:
                active.append((marker_path, old, old_sha, temporary, preferred))
            elif (candidate is not None and (candidate.st_dev, candidate.st_ino) == staged
                  and stat.S_ISREG(candidate.st_mode) and stat.S_IMODE(candidate.st_mode) == row["mode"]
                  and matches_original(current, old["original"]) and current_sha == row["before_sha256"]
                  and access.pinned_sha(temporary, state=state, deadline=deadline) == row["after_sha256"]):
                pending.append((marker_path, old, old_sha, temporary, preferred))
        workflow.require(len(active) <= 1, "Multiple archive index swaps claim the current file")
        chosen = active[0] if active else pending[0] if pending else None
        if chosen is None:
            if current_sha == row["after_sha256"] and not markers:
                workflow.require(stat.S_IMODE(current.st_mode) == row["mode"], "Archive index permissions changed")
                done = {"schema_version": 1, "run_id": value["run_id"], "transaction_sha256": transaction_sha,
                        "path": str(path), "before_sha256": row["before_sha256"], "after_sha256": row["after_sha256"],
                        "mode": row["mode"], "kind": "observed", "swap_path": None, "swap_sha256": None,
                        "backup_path": row["baseline_path"], "backup_sha256": row["before_sha256"]}
                publish_done(done_path, done, contract, value, workflow=workflow, journal=journal)
                return validate_done(done, contract, value, transaction_sha, row, workflow=workflow, journal=journal,
                                     access=access, deadline=deadline)
            workflow.require(current_sha == row["before_sha256"] and stat.S_IMODE(current.st_mode) == row["mode"],
                             "Archive index changed after review")
            for attempt in range(16):
                temporary, nonce = access.temporary_candidate(path.parent, "ship-index-", eligible_path)
                workflow.guard_path(temporary, value)
                try:
                    fd = os.open(temporary.name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
                    break
                except FileExistsError:
                    if attempt == 15:
                        raise
            with os.fdopen(fd, "w+b") as output:
                staged = os.fstat(output.fileno())
                access.copy_checked(row["preview_path"], output, row["after_sha256"], workflow=workflow, deadline=deadline)
                os.fchmod(output.fileno(), row["mode"])
                output.flush()
                os.fsync(output.fileno())
            os.fsync(directory)
            archive = root / "archive"
            with state.open_directory(archive) as archive_dir:
                proposed = archive / ("index-original-" + key_for(str(path)) + "-" + nonce + ".bin")
                backup = proposed if os.fstat(archive_dir).st_dev == os.fstat(directory).st_dev and eligible_path(proposed) else temporary
            marker = {"schema_version": 1, "run_id": value["run_id"], "transaction_sha256": transaction_sha,
                      "path": str(path), "before_sha256": row["before_sha256"], "after_sha256": row["after_sha256"],
                      "mode": row["mode"], "nonce": nonce, "temporary_path": str(temporary),
                      "staged_device": staged.st_dev, "staged_inode": staged.st_ino,
                      "original": source_identity(current), "preferred_backup": str(backup)}
            swap_path = legacy_swap.with_name(legacy_swap.stem + "-" + nonce + ".json")
            journal.publish(swap_path, marker, policy_contract=str(contract))
            marker, marker_sha = read(swap_path, value, workflow=workflow, journal=journal)
            temporary, preferred = validate_marker(marker, contract, value, transaction_sha, row, workflow=workflow, access=access)
        else:
            swap_path, marker, marker_sha, temporary, preferred = chosen
        workflow.require(eligible_path(temporary) and eligible_path(preferred), "Archive index temporary path is not certification-safe")
        current = access.stat_at(directory, path.name)
        candidate = access.stat_at(directory, temporary.name)
        staged_identity = (marker["staged_device"], marker["staged_inode"])
        if candidate is not None and (candidate.st_dev, candidate.st_ino) == staged_identity:
            workflow.require(matches_original(current, marker["original"]) and
                             access.pinned_sha(path, state=state, deadline=deadline) == row["before_sha256"] and
                             access.pinned_sha(temporary, state=state, deadline=deadline) == row["after_sha256"],
                             "Archive index changed before its atomic swap")
            access.exchange_entries(directory, path.name, directory, temporary.name)
            os.fsync(directory)
            current = access.stat_at(directory, path.name)
            candidate = access.stat_at(directory, temporary.name)
        workflow.require(current is not None and (current.st_dev, current.st_ino) == staged_identity
                         and stat.S_IMODE(current.st_mode) == row["mode"]
                         and access.pinned_sha(path, state=state, deadline=deadline) == row["after_sha256"],
                         "Archive index changed during its atomic swap")
        backup = preferred
        if candidate is not None:
            try:
                valid = (matches_original(candidate, marker["original"], historical=True)
                         and access.pinned_sha(temporary, state=state, deadline=deadline) == row["before_sha256"])
            except (ValueError, OSError):
                valid = False
            if not valid:
                if access.stat_at(directory, path.name) is not None and os.path.samestat(current, access.stat_at(directory, path.name)):
                    access.exchange_entries(directory, path.name, directory, temporary.name)
                    os.fsync(directory)
                raise ValueError("Archive index changed during its atomic swap; inspect " + str(path) + " and " + str(temporary))
            if preferred != temporary:
                with state.open_directory(preferred.parent) as target_dir:
                    try:
                        access.exclusive_rename(directory, temporary.name, target_dir, preferred.name)
                        os.fsync(directory)
                        os.fsync(target_dir)
                    except (FileExistsError, OSError):
                        backup = temporary
        workflow.guard_path(backup, value)
        backup_info = state.capture_lstat(backup)
        workflow.require(matches_original(backup_info, marker["original"], historical=True)
                         and access.pinned_sha(backup, state=state, deadline=deadline) == row["before_sha256"],
                         "Archive index original was not preserved")
        done = {"schema_version": 1, "run_id": value["run_id"], "transaction_sha256": transaction_sha,
                "path": str(path), "before_sha256": row["before_sha256"], "after_sha256": row["after_sha256"],
                "mode": row["mode"], "kind": "swapped", "swap_path": str(swap_path), "swap_sha256": marker_sha,
                "backup_path": str(backup), "backup_sha256": row["before_sha256"]}
        publish_done(done_path, done, contract, value, workflow=workflow, journal=journal)
        return validate_done(done, contract, value, transaction_sha, row, workflow=workflow, journal=journal,
                             access=access, deadline=deadline)
