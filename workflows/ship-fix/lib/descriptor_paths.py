"""Open paths through directory descriptors without following symlinks."""

from contextlib import contextmanager
import os
from pathlib import Path
import stat


@contextmanager
def open_directory(path, *, create=False, require):
    """Open an absolute directory one component at a time without following links."""
    path = Path(path)
    require(path.is_absolute() and ".." not in path.parts, "Expected a resolved directory path")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def capture_lstat(path, *, open_directory):
    if path == path.parent:
        return path.lstat()
    with open_directory(path.parent) as parent:
        return os.stat(path.name, dir_fd=parent, follow_symlinks=False)


def capture_readlink(path, *, open_directory):
    with open_directory(path.parent) as parent:
        return os.readlink(path.name, dir_fd=parent)


@contextmanager
def capture_open(path, expected=None, *, open_directory, require):
    with open_directory(path.parent) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        require(stat.S_ISREG(info.st_mode) and (expected is None or os.path.samestat(info, expected)),
                "Source or metadata changed while opening a file")
        yield handle


def capture_bytes(path, *, capture_open):
    with capture_open(path) as handle:
        return handle.read()
