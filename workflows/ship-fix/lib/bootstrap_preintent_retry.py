"""Reconcile a detached bootstrap worker that failed before intent."""

import fcntl
import hashlib
import os
from pathlib import Path


def paths(directory, identifier):
    directory = Path(directory)
    return (directory / (identifier + "-worker-retired.json"), directory / (identifier + "-worker-stderr"),
            directory / (identifier + "-worker-request.json"), directory / "bootstrap-config.json")


def validate_launch(directory, identifier, argv, cwd, payload, locks, deadline, *, policies, state, journal):
    _, _, launch_path, config_path = paths(directory, identifier)
    for path in (launch_path, config_path):
        state.guard_excluded_paths(path, policies, pinned=bool(policies))
    launch, _ = journal.read(launch_path)
    if argv is None:
        recorded = launch.get("argv") if isinstance(launch, dict) else None
        worker = str(Path(__file__).with_name("autonomous_bootstrap.py").resolve())
        if (not isinstance(recorded, list) or len(recorded) != 5 or not isinstance(recorded[0], str)
                or not Path(recorded[0]).is_absolute() or recorded[1:] != ["-I", "-B", worker, "--worker"]):
            raise ValueError("Invalid retired bootstrap worker command")
        state.guard_excluded_paths(Path(recorded[0]), policies, pinned=bool(policies))
        argv = recorded
    expected = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd),
                "stdin_sha256": hashlib.sha256(payload.encode()).hexdigest(), "locks": locks, "policy_contract": None}
    if deadline is not None:
        expected["deadline"] = deadline
    if launch != expected:
        raise ValueError("Bootstrap worker launch differs from its frozen request")
    return launch


def decision(directory, identifier, argv, cwd, payload, locks, deadline, *, policies, state, journal):
    marker, diagnostic, launch_path, config_path = paths(directory, identifier)
    for path in (marker, diagnostic, launch_path, config_path):
        state.guard_excluded_paths(path, policies, pinned=bool(policies))
    validate_launch(directory, identifier, argv, cwd, payload, locks, deadline,
                    policies=policies, state=state, journal=journal)
    with journal.open_regular(diagnostic) as handle:
        if not handle.read():
            raise ValueError("Bootstrap worker has no failure diagnostic")
    return {"schema_version": 1, "id": identifier, "config_sha256": journal.file_sha256(config_path),
            "launch_sha256": journal.file_sha256(launch_path), "diagnostic_sha256": journal.file_sha256(diagnostic)}


def record(directory, identifier, argv, cwd, payload, locks, deadline, *, policies, state, journal):
    """Publish the retirement under the same lock used to dispatch the worker."""
    marker, _, _, _ = paths(directory, identifier)
    state.guard_excluded_paths(Path(directory), policies, scope=True, pinned=bool(policies))
    state.guard_excluded_paths(Path(directory) / (identifier + ".lock"), policies, pinned=bool(policies))
    with journal.open_directory(directory) as parent:
        fd = journal.descriptor_paths.open_shared_file(identifier + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                       0o600, dir_fd=parent)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            if journal._inspect_at(parent, identifier).get("status") != "absent":
                return False
            evidence = decision(directory, identifier, argv, cwd, payload, locks, deadline,
                                policies=policies, state=state, journal=journal)
            try:
                journal.publish(marker, evidence)
            except FileExistsError:
                stored, _ = journal.read(marker)
                if stored != evidence:
                    raise ValueError("Bootstrap worker retry evidence changed")
            return True
        finally:
            os.close(fd)


def validate(directory, identifier, argv, cwd, payload, locks, deadline, *, policies, state, journal):
    marker, *_ = paths(directory, identifier)
    state.guard_excluded_paths(marker, policies, pinned=bool(policies))
    stored, _ = journal.read(marker)
    if stored != decision(directory, identifier, argv, cwd, payload, locks, deadline,
                          policies=policies, state=state, journal=journal):
        raise ValueError("Bootstrap worker retry evidence changed")
    status = journal.inspect(directory, identifier).get("status")
    if status == "running":
        raise BlockingIOError("Bootstrap worker lock is busy")
    if status != "absent":
        raise ValueError("Bootstrap worker is not confirmed absent")
