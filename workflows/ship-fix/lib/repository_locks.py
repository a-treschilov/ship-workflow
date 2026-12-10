"""Local advisory locks shared by autonomous runs that use the same repositories."""

import hashlib
import os
from pathlib import Path
import stat


def directory(*, create=False):
    root = Path("/tmp").resolve() / ("ship-workflow-locks-" + str(os.getuid()))
    if create:
        try:
            root.mkdir(mode=0o700)
        except FileExistsError:
            pass
    try:
        info = root.lstat()
    except FileNotFoundError:
        if create:
            raise
        return root
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError("Repository lock directory is not private to this user")
    return root


def paths(roots, *, write):
    if not isinstance(roots, list) or not roots:
        raise ValueError("Repository locks need at least one root")
    resolved = set()
    for root in roots:
        path = Path(root)
        if not path.is_absolute() or not path.is_dir():
            raise ValueError("Repository lock root must be an existing absolute directory")
        resolved.add(str(path.resolve()))
    base = directory()
    mode = "exclusive" if write else "shared"
    names = sorted(hashlib.sha256(root.encode()).hexdigest() + ".lock" for root in resolved)
    return [{"path": str(base / name), "mode": mode} for name in names]
