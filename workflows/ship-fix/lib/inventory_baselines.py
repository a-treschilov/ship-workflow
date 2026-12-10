"""Stage and verify policy-limited inventory baselines."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat


def entry_state(path, info, *, state, deadline=None):
    """Hash regular files incrementally; observe links and special files without opening them."""
    identity = lambda item: (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_ctime_ns, item.st_mode)
    if stat.S_ISLNK(info.st_mode):
        target = state.capture_readlink(path)
        state.require(identity(state.capture_lstat(path)) == identity(info), "Source changed during inventory")
        return {"kind": "symlink", "target": target}
    if not stat.S_ISREG(info.st_mode):
        state.require(identity(state.capture_lstat(path)) == identity(info), "Source changed during inventory")
        return {"kind": "special", "type": stat.S_IFMT(info.st_mode), "mode": stat.S_IMODE(info.st_mode),
                "device": info.st_dev, "inode": info.st_ino, "rdev": info.st_rdev, "ctime_ns": info.st_ctime_ns}
    digest = hashlib.sha256()
    with state.capture_open(path, expected=info) as reader:
        while True:
            if deadline is not None and datetime.now(timezone.utc) >= deadline:
                raise TimeoutError("Run deadline reached during source inventory")
            block = reader.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
        state.require(identity(os.fstat(reader.fileno())) == identity(info), "Source changed during inventory")
    return {"kind": "file", "execute_bits": stat.S_IMODE(info.st_mode) & 0o111, "sha256": digest.hexdigest()}


def stage_all(source, directory, *, state, guard, stage_baseline, deadline=None):
    for path, expected in sorted(source["files"].items()):
        if deadline is not None and datetime.now(timezone.utc) >= deadline:
            raise TimeoutError("Run deadline reached during baseline preservation")
        stage_baseline(Path(source["repo_path"]), directory, path, expected, state=state, guard=guard, deadline=deadline)


def verify_all(source, directory, *, state, guard, entry_state, policies, label, deadline=None):
    for relative, expected in sorted(source["files"].items()):
        if deadline is not None and datetime.now(timezone.utc) >= deadline:
            raise TimeoutError("Run deadline reached during baseline verification")
        state.relative_path(relative)
        marker = state.baseline_marker_directory(directory) / (state.digest(relative) + ".json")
        entry = directory / relative
        guard(marker)
        guard(entry.parent)
        payload = json.loads(state.capture_bytes(marker))
        if expected.get("kind") == "special":
            state.require(payload == {"path": relative, "state": expected} and not state.guarded_exists(entry, policies),
                          label + " special inventory baseline changed")
        else:
            info = state.capture_lstat(entry)
            state.require(payload == {"path": relative, "state": expected}
                          and entry_state(entry, info, state=state, deadline=deadline) == expected,
                          label + " inventory baseline changed")
