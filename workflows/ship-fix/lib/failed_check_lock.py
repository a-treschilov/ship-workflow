"""Serialize failed-check reservations with phase and edit authorization."""

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import stat
import time


@contextmanager
def hold(contract_path, *, workflow, deadline=None, create=True):
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    directory = workflow.guarded_resolve(contract.parent.absolute(), value) / "operations"
    path = directory / "failed-check-boundary.lock"
    workflow.guard_path(directory, value)
    workflow.guard_path(path, value)
    with workflow.state.open_directory(directory, create=create) as parent:
        descriptor = (workflow._load_internal("descriptor_paths").open_shared_file(
            path.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=parent) if create else
            os.open(path.name, os.O_RDWR | os.O_NOFOLLOW, dir_fd=parent))
        try:
            if deadline is None:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
            else:
                while True:
                    if datetime.now(timezone.utc) >= deadline:
                        raise TimeoutError("Autonomous deadline expired while waiting for failed-check boundary")
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        time.sleep(min(0.05, max(0, (deadline - datetime.now(timezone.utc)).total_seconds())))
            def verify_existing():
                named = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                opened = os.fstat(descriptor)
                if not stat.S_ISREG(named.st_mode) or not os.path.samestat(named, opened):
                    raise ValueError("Failed-check boundary lock changed during observation")
            if not create:
                verify_existing()
            yield
            if not create:
                verify_existing()
        finally:
            os.close(descriptor)
