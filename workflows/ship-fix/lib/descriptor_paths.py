"""Open paths through directory descriptors without following symlinks."""

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import stat


def open_shared_file(name, flags, mode, *, dir_fd):
    """Open or create a shared file without following links.

    Some systems return ENOENT when two callers concurrently open the same
    absent file with O_CREAT. Exclusive creation followed by opening the winner
    avoids that race. A concurrent removal is retried only a bounded number of
    times; all other errors remain visible.
    """
    if not flags & os.O_CREAT or flags & os.O_EXCL or not flags & os.O_NOFOLLOW:
        raise ValueError("Shared file flags require O_CREAT and O_NOFOLLOW without O_EXCL")
    for attempt in range(4):
        try:
            return os.open(name, flags | os.O_EXCL, mode, dir_fd=dir_fd)
        except FileExistsError:
            try:
                return os.open(name, flags & ~os.O_CREAT, dir_fd=dir_fd)
            except FileNotFoundError:
                if attempt == 3:
                    raise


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


class GuardedPathDepthLimit(Exception):
    """Use the bounded-descriptor fallback for an unusually deep guarded path."""


def resolve_guarded_pinned(path, names, unknown_roots=(), *, scope=False,
                           check_path_exclusions, spelling_key, require):
    """Resolve once through pinned directory descriptors, checking policy before each lookup."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    current = Path(path.anchor)
    stack = [(current, os.open(current, flags), "directory")]
    pending = list(path.parts[1:])
    links = 0
    try:
        while pending:
            if len(stack) > 64:
                raise GuardedPathDepthLimit
            part = pending.pop(0)
            if part == ".":
                continue
            if part == "..":
                if len(stack) > 1:
                    _, descriptor, _ = stack.pop()
                    if descriptor is not None:
                        os.close(descriptor)
                current = stack[-1][0]
                continue
            candidate = current / part
            check_path_exclusions(candidate, names, scope=scope and not pending)
            if any(spelling_key(candidate.as_posix()).endswith("/" + spelling_key(exclusion))
                   for table in unknown_roots for exclusion in table.read_excludes):
                return None
            parent_fd, parent_kind = stack[-1][1:]
            if parent_fd is None:
                if parent_kind != "missing":
                    raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(current))
                current = candidate
                stack.append((current, None, "missing"))
                continue
            try:
                info = os.stat(part, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                current = candidate
                stack.append((current, None, "missing"))
                continue
            if stat.S_ISLNK(info.st_mode):
                links += 1
                require(links <= 40, "Too many symlinks")
                target_text = os.readlink(part, dir_fd=parent_fd)
                after = os.stat(part, dir_fd=parent_fd, follow_symlinks=False)
                require(stat.S_ISLNK(after.st_mode) and os.path.samestat(info, after)
                        and os.readlink(part, dir_fd=parent_fd) == target_text,
                        "Symlink changed while resolving a guarded path")
                target = Path(target_text)
                if target.is_absolute():
                    while len(stack) > 1:
                        _, descriptor, _ = stack.pop()
                        if descriptor is not None:
                            os.close(descriptor)
                    current = stack[0][0]
                    pending = list(target.parts[1:]) + pending
                else:
                    pending = list(target.parts) + pending
                continue
            current = candidate
            if stat.S_ISDIR(info.st_mode) and pending and pending[0] != "..":
                descriptor = os.open(part, flags, dir_fd=parent_fd)
                try:
                    require(os.path.samestat(info, os.fstat(descriptor)),
                            "Directory changed while resolving a guarded path")
                except BaseException:
                    os.close(descriptor)
                    raise
                stack.append((current, descriptor, "directory"))
            else:
                stack.append((current, None, "directory" if stat.S_ISDIR(info.st_mode) else "non-directory"))
        for index in range(1, len(stack)):
            path_item, descriptor, _ = stack[index]
            if descriptor is None:
                break
            parent_fd = stack[index - 1][1]
            try:
                named = os.stat(path_item.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError as error:
                raise ValueError("Directory changed while resolving a guarded path") from error
            require(stat.S_ISDIR(named.st_mode) and os.path.samestat(named, os.fstat(descriptor)),
                    "Directory changed while resolving a guarded path")
        if scope:
            check_path_exclusions(current, names, scope=True)
        return current
    finally:
        for _, descriptor, _ in reversed(stack):
            if descriptor is not None:
                os.close(descriptor)
