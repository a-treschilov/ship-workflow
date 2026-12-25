"""Atomically retire an operation that failed before publishing intent."""

import fcntl
import os
from pathlib import Path


def binding_paths(contract, value, identifier, *, workflow, journal):
    """Return the binding referenced by a validated launch, if it has one."""
    directory = Path(contract).parent / "operations"
    launch_path = directory / (identifier + "-worker-request.json")
    workflow.guard_path(launch_path, value)
    launch, _ = journal.read(launch_path)
    if not isinstance(launch, dict) or "worker_binding_sha256" not in launch:
        return []
    binding = directory / (identifier + "-worker-binding.json")
    workflow.guard_path(binding, value)
    return [str(binding)]


def record(contract, value, identifier, marker, make_decision, *, workflow, journal):
    """Publish the failure evidence while holding the same lock as dispatch."""
    marker = Path(marker)
    directory = marker.parent
    workflow.guard_path(directory / (identifier + ".lock"), value)
    workflow.guard_path(marker, value)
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
            evidence = make_decision()
            try:
                journal.publish(marker, evidence, policy_contract=str(contract))
            except FileExistsError:
                stored, _ = journal.read(marker)
                if stored != evidence:
                    raise ValueError("Pre-intent retry evidence changed")
            return True
        finally:
            os.close(fd)
