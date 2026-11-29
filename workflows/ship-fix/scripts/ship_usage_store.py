"""Atomic run-local storage for normalized usage observations.

The caller holds the run directory's exclusive lifecycle lock. Observations are
immutable and addressed by their canonical content hash so that retries are
idempotent and different observations are retained for reconciliation.
"""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import secrets
import stat


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()


def read_at(directory_fd, name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("Usage artifact must be a regular file")
        return json.load(handle)


def configured_model(root, scripts, guard_path, open_path, policies, role, host):
    """Read the role assignment and host override at the dispatch boundary."""
    if not role or host not in {"claude", "codex"}:
        return None
    try:
        config = guard_path(root / ".agents/agent-models.yaml", policies, pinned=True)
        with open_path(config) as handle:
            config_text = handle.read().decode("utf-8")
        spec = importlib.util.spec_from_file_location("usage_models", scripts / "agent_models.py")
        models = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(models)
        assignments, _, _ = models.parse_config_text(config_text, config)
        overrides = models.host_overrides(config_text, config)
        return overrides.get(host, {}).get(role, assignments[role])
    except (OSError, ValueError, UnicodeError, KeyError):
        return None


def merge_locked(root, run_id, observations):
    """Publish new normalized observations while holding the run lock.

    The artifact never accepts an unexpected schema or run identity. The
    caller supplies only derived identifiers and measurements, never raw host
    records. A failure before replacement leaves the previous file intact.
    """
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("Invalid usage run ID")
    root = Path(root)
    directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temporary = None
    try:
        try:
            os.stat("setup-replacement.json", dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("This setup run has been replaced")
        artifact = read_at(directory_fd, "usage.json")
        if artifact is None:
            artifact = {"schema_version": 1, "run_id": run_id, "observations": {}}
        if (not isinstance(artifact, dict) or artifact.get("schema_version") != 1
                or artifact.get("run_id") != run_id or not isinstance(artifact.get("observations"), dict)):
            raise ValueError("Invalid or unsupported usage artifact")
        for digest, observation in artifact["observations"].items():
            if (not isinstance(observation, dict) or not isinstance(digest, str)
                    or hashlib.sha256(canonical(observation)).hexdigest() != digest):
                raise ValueError("Invalid stored usage observation hash")
        changed = False
        for observation in observations:
            if not isinstance(observation, dict):
                raise ValueError("Usage observation must be an object")
            digest = hashlib.sha256(canonical(observation)).hexdigest()
            existing = artifact["observations"].get(digest)
            if existing is not None and existing != observation:
                raise ValueError("Conflicting usage observation hash")
            if existing is None:
                artifact["observations"][digest] = observation
                changed = True
        if not changed:
            return False
        payload = json.dumps(artifact, sort_keys=True, ensure_ascii=True, indent=2).encode() + b"\n"
        temporary = ".usage-" + secrets.token_hex(16) + ".tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory_fd)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, "usage.json", src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        temporary = None
        os.fsync(directory_fd)
        return True
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary, dir_fd=directory_fd)
            except FileNotFoundError:
                pass
        os.close(directory_fd)
