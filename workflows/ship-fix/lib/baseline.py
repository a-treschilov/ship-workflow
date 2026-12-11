"""Capture first-touch baselines and compare source changes."""

import difflib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any, NamedTuple


class BaselineAccess(NamedTuple):
    PathNames: Any
    baseline_record: Any
    capture_bytes: Any
    capture_lstat: Any
    digest: Any
    file_state: Any
    guard_excluded_paths: Any
    guarded_exists: Any
    load: Any
    open_directory: Any
    relative_path: Any
    require: Any
    safe_path: Any
    spelling_key: Any
    write_once: Any


def marker_directory(directory):
    """Keep full-inventory metadata separate from arbitrary repository paths."""
    directory = Path(directory)
    if (directory.name == "baselines" and directory.parent.parent.name == "inventory-candidates"
            and re.fullmatch(r"candidate-[0-9a-f]{32}", directory.parent.name)):
        return directory.parent / "markers"
    return directory / ".ship-state"


def baseline_record(root, directory, path, *, guard=Path, pinned=False, access):
    PathNames = access.PathNames
    capture_lstat = access.capture_lstat
    digest = access.digest
    file_state = access.file_state
    load = access.load
    open_directory = access.open_directory
    relative_path = access.relative_path
    require = access.require
    safe_path = access.safe_path
    spelling_key = access.spelling_key
    markers = guard(marker_directory(directory))
    if pinned:
        marker_name = digest(path) + ".json"
        try:
            with open_directory(markers) as descriptor:
                with os.scandir(descriptor) as entries:
                    names = sorted(entry.name for entry in entries if entry.name.endswith(".json"))
                records = []
                for name in names:
                    guard(markers / name)
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
                    with os.fdopen(fd, "rb") as handle:
                        info = os.fstat(handle.fileno())
                        require(stat.S_ISREG(info.st_mode), "Invalid baseline marker")
                        record = json.load(handle)
                    recorded_path = relative_path(record.get("path"))
                    require(name == digest(recorded_path) + ".json", "Baseline marker does not match path")
                    if name == marker_name or spelling_key(recorded_path) == spelling_key(path):
                        records.append(record)
        except FileNotFoundError:
            return None
        source = guard(root / path)
        try:
            capture_lstat(source)
        except FileNotFoundError:
            return next((record for record in records if record["path"] == path), None)
        names = PathNames(root, pinned=True)
        entry = names.key(path)
        matches = []
        for record in records:
            guard(root / record["path"])
            if names.key(record["path"]) == entry:
                target = safe_path(directory, record["path"], guard=guard)
                require(file_state(target, pinned=True) == record["state"], "Baseline was modified")
                matches.append(record)
        require(len(matches) <= 1, "Conflicting baseline markers for source path")
        return matches[0] if matches else None
    require(not markers.is_symlink(), "Symlinked baseline marker directory")
    marker = guard(markers / (digest(path) + ".json"))
    exact = None
    if os.path.lexists(marker):
        require(not marker.is_symlink() and marker.is_file(), "Invalid baseline marker")
        exact = load(marker)
        require(exact.get("path") == path, "Baseline marker does not match path")
    names = PathNames(root)
    guard(root / path)
    entry = names.key(path)
    if not os.path.lexists(safe_path(root, path, guard=guard)):
        return exact
    matches = [exact] if exact is not None else []
    for candidate in markers.glob("*.json") if markers.is_dir() else ():
        if candidate == marker:
            continue
        guard(candidate)
        require(not candidate.is_symlink() and candidate.is_file(), "Invalid baseline marker")
        record = load(candidate)
        name = relative_path(record.get("path"))
        require(candidate.name == digest(name) + ".json", "Baseline marker does not match path")
        if spelling_key(name) != spelling_key(path):
            continue
        guard(root / name)
        if names.key(name) == entry:
            require(file_state(safe_path(directory, name, guard=guard)) == record["state"], "Baseline was modified")
            matches.append(record)
    require(len(matches) <= 1, "Conflicting baseline markers for source path")
    return matches[0] if matches else None


def baseline(root, directory, path, *, pinned_directory=None, policies=(), access):
    baseline_record = access.baseline_record
    capture_bytes = access.capture_bytes
    capture_lstat = access.capture_lstat
    digest = access.digest
    file_state = access.file_state
    guard_excluded_paths = access.guard_excluded_paths
    guarded_exists = access.guarded_exists
    open_directory = access.open_directory
    require = access.require
    safe_path = access.safe_path
    write_once = access.write_once
    root = guard_excluded_paths(Path(root).absolute(), policies, pinned=bool(policies))
    if not policies:
        root = root.resolve()
    guard = lambda item: guard_excluded_paths(Path(item).absolute(), policies, pinned=bool(policies))
    source = safe_path(root, path, guard=guard if policies else Path)
    directory = Path(pinned_directory) if pinned_directory is not None else Path(directory).resolve()
    if pinned_directory is not None:
        with open_directory(directory, create=True):
            pass
    marker = marker_directory(directory) / (digest(path) + ".json")
    record = baseline_record(root, directory, path, guard=guard if policies else Path,
                             pinned=pinned_directory is not None)
    if record is not None:
        require(file_state(safe_path(directory, record["path"]), pinned=pinned_directory is not None) == record["state"], "Baseline was modified")
        return
    if policies:
        guard(source)
    before = file_state(source, pinned=bool(policies))
    target = safe_path(directory, path)
    require(not guarded_exists(target, policies), "Unrecorded baseline already exists")
    if before["kind"] == "file":
        with open_directory(target.parent, create=True) as parent:
            fd = os.open(target.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666, dir_fd=parent)
            with os.fdopen(fd, "wb") as handle:
                handle.write(capture_bytes(source) if policies else source.read_bytes())
                source_info = capture_lstat(source) if policies else source.stat()
                os.fchmod(handle.fileno(), stat.S_IMODE(source_info.st_mode))
    elif before["kind"] == "symlink":
        with open_directory(target.parent, create=True) as parent:
            os.symlink(before["target"], target.name, dir_fd=parent)
    require(file_state(source, pinned=bool(policies)) == before
            and file_state(target, pinned=pinned_directory is not None) == before,
            "Source changed during baseline capture")
    write_once(marker, {"path": path, "state": before}, pinned=True)


def delta(root, directory, scope, *, access):
    PathNames = access.PathNames
    baseline_record = access.baseline_record
    file_state = access.file_state
    require = access.require
    safe_path = access.safe_path
    root, directory = Path(root).resolve(), Path(directory).resolve()
    changes = []
    names = PathNames(root)
    seen = set()
    for name in scope:
        record = baseline_record(root, directory, name)
        require(record is not None, f"Missing first-touch record: {name}")
        old_path, new_path = safe_path(directory, record["path"]), safe_path(root, name)
        before, after = file_state(old_path), file_state(new_path)
        require(before == record["state"], f"Baseline modified: {name}")
        key = names.key(name)
        if before == after or key in seen:
            continue
        seen.add(key)
        entry = {"path": name, "before": before, "after": after}
        if before["kind"] in {"file", "missing"} and after["kind"] in {"file", "missing"}:
            try:
                old = old_path.read_text().splitlines(keepends=True) if before["kind"] == "file" else []
                new = new_path.read_text().splitlines(keepends=True) if after["kind"] == "file" else []
                entry["diff"] = "".join(difflib.unified_diff(old, new, "baseline/" + name, "current/" + name))
            except UnicodeError:
                entry["binary"] = True
        changes.append(entry)
    return {"repo_path": str(root), "diff_base": "baseline", "changes": changes}
