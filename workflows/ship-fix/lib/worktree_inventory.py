"""Capture permitted worktree entries without traversing workflow history."""

from datetime import datetime, timezone
import os
from pathlib import Path
import stat


def capture(root, run, value, repo, *, workflow, entry_state, reserved_directories, git, deadline=None):
    state = workflow.state
    root, run = Path(root), Path(run)
    state.require(root.is_absolute() and run.is_absolute(), "Inventory paths must be absolute")
    policies = workflow.read_policy(value)
    root = state.guard_excluded_paths(root, policies, pinned=bool(policies))
    if not policies:
        root, run = root.resolve(), run.resolve()
    state.require(root != run and not root.is_relative_to(run), "Active run cannot contain the inventory root")
    reserved = reserved_directories(run)
    if reserved:
        state.require(not any(root == path or root.is_relative_to(path) for path in reserved),
                      "Repository cannot be inside workflow history")
    tables = state.policy_tables(policies, pinned=True)
    state.require(repo in value.get("repo_paths", {}), "Unknown inventory repository")
    expected_root = state.guard_excluded_paths(Path(value["repo_paths"][repo]), policies, pinned=bool(policies))
    if not policies:
        expected_root = expected_root.resolve()
    state.require(root == expected_root, "Git inventory belongs to another repository" if git else
                  "Non-Git inventory belongs to another repository")
    state.check_path_exclusions(root / ".git", tables)
    with state.open_directory(root) as descriptor:
        try:
            os.stat(".git", dir_fd=descriptor, follow_symlinks=False)
            has_git = True
        except FileNotFoundError:
            has_git = False
    state.require(has_git == git, "Git inventory requires a Git repository" if git else
                  "Non-Git inventory cannot scan a Git repository")
    effective_excludes = state.effective_read_excludes(root, tables, value.get("read_excludes", {}).get(repo, []))
    names = state.PathNames(root, effective_excludes, pinned=True)

    def permitted(path):
        if path == run or path.is_relative_to(run):
            return False
        try:
            state.check_path_exclusions(path, tables)
            return True
        except ValueError as error:
            if str(error) == "Path intersects read_excludes":
                return False
            raise

    def scan():
        if deadline is not None and datetime.now(timezone.utc) >= deadline:
            raise TimeoutError("Run deadline reached during source inventory")
        tracked, _, head = state.restricted_git_capture(names, root / ".git", tables) if git else (set(), set(), None)
        files = {}
        pending = [root]
        while pending:
            if deadline is not None and datetime.now(timezone.utc) >= deadline:
                raise TimeoutError("Run deadline reached during source inventory")
            directory = pending.pop()
            with state.open_directory(directory) as descriptor:
                for name in sorted(os.listdir(descriptor), reverse=True):
                    if state.spelling_key(name) == ".git":
                        try:
                            marker = os.stat(".git", dir_fd=descriptor, follow_symlinks=False)
                            entry = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                        except FileNotFoundError:
                            state.require(not (git and directory == root), "Git marker changed during inventory")
                        else:
                            if os.path.samestat(marker, entry):
                                continue
                    path = directory / name
                    if not permitted(path):
                        continue
                    relative = path.relative_to(root).as_posix()
                    if names.excluded(relative):
                        continue
                    info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                    if path in reserved and stat.S_ISDIR(info.st_mode):
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(path)
                    else:
                        files[relative] = entry_state(path, info, state=state, deadline=deadline)
        for relative in sorted(tracked):
            path = root / relative
            if not any(path.is_relative_to(directory) for directory in reserved):
                continue
            state.require(not path.is_relative_to(run), "Tracked Git source overlaps active workflow history")
            if not permitted(path) or names.excluded(relative):
                continue
            try:
                info = state.capture_lstat(path)
            except FileNotFoundError:
                continue
            files[relative] = entry_state(path, info, state=state, deadline=deadline)
        payload = {"repo_path": str(root), "head": head, "files": files}
        return {**payload, "fingerprint": state.digest(payload)}

    first, second = scan(), scan()
    state.require(first == second, "Git source changed during inventory" if git else "Non-Git source changed during inventory")
    return first
