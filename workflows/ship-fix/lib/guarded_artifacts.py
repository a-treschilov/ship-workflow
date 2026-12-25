"""Read and validate workflow artifacts under inherited repository read policies."""

from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import stat


class GuardedArtifacts:
    """Use the state helper's descriptor-based primitives for guarded artifact access."""

    def __init__(self, state):
        self.state = state

    def sha(self, path):
        with Path(path).open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()

    def read_policy(self, value):
        if value is None:
            return ()
        if "_read_policy" in value:
            return value["_read_policy"]
        return self.declared_read_policy(value)

    def declared_read_policy(self, value):
        return self.state.read_policy_input(value)

    def with_read_policy(self, value, inherited):
        by_root = {}
        for root, paths in (*self.declared_read_policy(value), *inherited):
            by_root.setdefault(root, set()).update(paths)
        return {
            **value,
            "_read_policy": tuple(sorted((root, tuple(sorted(paths))) for root, paths in by_root.items())),
        }

    def guard_path(self, path, value, *, scope=False):
        self.state.guard_excluded_paths(path, self.read_policy(value), scope=scope)
        return Path(path)

    def guarded_resolve(self, path, value):
        self.state.require(
            isinstance(path, (str, Path)) and Path(path).is_absolute(), "Expected absolute path"
        )
        policies = self.read_policy(value)
        resolved = self.state.guard_excluded_paths(Path(path).absolute(), policies, pinned=bool(policies))
        return resolved if policies else resolved.resolve()

    def run_local_evidence_path(self, path, root, value, label):
        self.state.require(
            isinstance(path, str) and Path(path).is_absolute(), f"{label} needs an absolute path"
        )
        self.state.require(
            self.guarded_resolve(path, value).is_relative_to(self.guarded_resolve(root, value)),
            f"{label} must be run-local",
        )
        return self.absolute_file(path, value)

    def require_writable_run(self, path, contract_path, value):
        path = Path(path).absolute()
        policies = self.read_policy(value)
        self.state.guard_excluded_paths(path, policies, pinned=bool(policies))
        output_run = self.state.output_run_root(path, policies)
        self.state.require(
            output_run is None or output_run == self.guarded_resolve(contract_path, value).parent,
            "Writable path cannot be inside a different run",
        )

    def guarded_entries(self, directory, value, *, skip_names=(), pinned=False):
        """List names and types through a pinned descriptor after applying the read policy."""
        directory = Path(directory).absolute()
        policies = self.read_policy(value)
        guarded = self.state.guard_excluded_paths(directory, policies, pinned=bool(policies) or pinned)
        if pinned:
            self.state.require(guarded == directory, "Directory cannot contain symlinks")
        elif not policies:
            guarded = guarded.resolve()
        with ExitStack() as stack:
            try:
                fd = stack.enter_context(self.state.open_directory(guarded))
            except FileNotFoundError:
                return []
            with os.scandir(fd) as entries:
                names = sorted(entry.name for entry in entries)
            result = []
            for name in names:
                if name in skip_names:
                    continue
                self.state.guard_excluded_paths(directory / name, policies, pinned=bool(policies))
                try:
                    mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
                except FileNotFoundError:
                    if (re.fullmatch(r"\.(?:ship-write|operation|usage)-[0-9a-f]{32}\.tmp", name)
                            or re.fullmatch(r"\.setup-replacement-[0-9a-f]{32}", name)):
                        continue
                    raise
                result.append((name, mode))
            return result

    def guarded_names(self, directory, value, *, skip_names=(), pinned=False):
        return [name for name, _ in self.guarded_entries(directory, value, skip_names=skip_names, pinned=pinned)]

    def guarded_sha(self, path, value):
        policies = self.read_policy(value)
        if not policies:
            return self.sha(path)
        guarded = self.state.guard_excluded_paths(Path(path).absolute(), policies, pinned=True)
        with self.state.capture_open(guarded) as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()

    def guarded_load(self, path, value):
        policies = self.read_policy(value)
        if not policies:
            return self.state.load(path)
        guarded = self.state.guard_excluded_paths(Path(path).absolute(), policies, pinned=True)
        with self.state.capture_open(guarded) as handle:
            return json.load(handle)

    def guarded_bytes(self, path, value):
        policies = self.read_policy(value)
        if not policies:
            return Path(path).read_bytes()
        guarded = self.state.guard_excluded_paths(Path(path).absolute(), policies, pinned=True)
        return self.state.capture_bytes(guarded)

    def guarded_exists(self, path, value):
        path = Path(path).absolute()
        policies = self.read_policy(value)
        if not policies:
            self.state.require(not path.is_symlink(), f"Artifact cannot be a symlink: {path}")
            return path.exists()
        self.state.guard_excluded_paths(path, policies, pinned=True)
        parent = self.state.guard_excluded_paths(path.parent, policies, pinned=True)
        try:
            with self.state.open_directory(parent) as fd:
                info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
                self.state.require(not stat.S_ISLNK(info.st_mode), f"Artifact cannot be a symlink: {path}")
            return True
        except FileNotFoundError:
            return False

    def absolute_file(self, path, value=None):
        self.state.require(
            isinstance(path, (str, Path)) and Path(path).is_absolute(), f"Missing absolute file: {path}"
        )
        path = self.guard_path(path, value)
        if value and value.get("external_stores"):
            self.require_local_mode(path, value)
        if value is not None and self.read_policy(value):
            guarded = self.state.guard_excluded_paths(path, self.read_policy(value), pinned=True)
            try:
                with self.state.capture_open(guarded):
                    pass
            except OSError as error:
                raise ValueError(f"Missing absolute file: {path}") from error
        else:
            self.state.require(path.is_file(), f"Missing absolute file: {path}")
        return path

    def require_local_mode(self, path, value):
        declarations = value.get("external_stores", {})
        if not declarations:
            return
        resolved = Path(path).absolute().resolve()
        for declaration in declarations.values():
            root = Path(declaration["path"])
            self.state.require(
                len(resolved.parts) < len(root.parts)
                or not self.state.same_path_prefix(resolved, root, pinned=True),
                "STORE files must use an explicit external binding",
            )

    def scope_input(self, path, value, *, optional=False):
        self.state.require(
            isinstance(path, (str, Path)) and Path(path).is_absolute(), f"Missing absolute file: {path}"
        )
        policies = self.read_policy(value)
        source = self.state.guard_excluded_paths(Path(path), policies, pinned=bool(policies))
        try:
            return self.state.scope_paths(source, pinned=bool(policies))
        except FileNotFoundError as error:
            if optional:
                return []
            raise ValueError(f"Missing absolute file: {path}") from error

    def repo_read_excludes(self, value, repo):
        policies = self.read_policy(value)
        if not policies:
            return ()
        root = self.state.guard_excluded_paths(value["repo_paths"][repo], policies)
        exclusions = set()
        for other, paths in policies:
            source_root = self.state.guard_excluded_paths(other, policies)
            for path in paths:
                protected = source_root / path
                if len(protected.parts) > len(root.parts) and self.state.same_path_prefix(protected, root):
                    exclusions.add("/".join(protected.parts[len(root.parts) :]))
        return tuple(sorted(exclusions))

    def run_local_path(self, value, path, *, file=False):
        self.state.require(
            isinstance(path, (str, Path)) and Path(path).is_absolute(), "Expected absolute run-local path"
        )
        path = Path(path)
        guarded = self.state.guard_excluded_paths(
            path, self.read_policy(value), pinned=bool(self.read_policy(value))
        )
        root = Path(value["_contract_path"]).parent.resolve()
        self.state.require(guarded.resolve().is_relative_to(root), "Artifact must be run-local")
        if file:
            self.state.require(path.is_file(), f"Missing run-local file: {path}")
        return path

    def checked_local_artifact(self, value, raw):
        path = self.run_local_path(value, raw, file=True)
        self.canonical_run_artifact(value, path)
        return path

    def canonical_run_artifact(self, value, path):
        declared = Path(value["_contract_path"]).parent
        root = declared.resolve()
        if path.is_relative_to(declared):
            candidate = root / path.relative_to(declared)
        else:
            candidate = path
        self.state.require(
            candidate.is_relative_to(root) and candidate.resolve() == candidate,
            "Bound artifact cannot be a symlink or non-canonical path",
        )
        return candidate

    def local_snapshot_source(self, raw, value):
        path = Path(raw)
        policies = self.read_policy(value)
        source = self.state.guard_excluded_paths(path, policies, pinned=bool(policies))
        if value.get("external_stores") and not policies:
            source = source.parent.resolve() / source.name
        self.state.require(not path.is_symlink(), f"Snapshot source cannot be a symlink: {path}")
        self.require_local_mode(source, value)
        self.state.require(source.is_file(), f"Missing absolute file: {path}")
        return source

    def snapshot_reads_pinned(self, value):
        return bool(self.read_policy(value) or value.get("external_stores"))

    def local_digest(self, raw, value):
        source = self.local_snapshot_source(raw, value)
        if self.snapshot_reads_pinned(value):
            with self.state.capture_open(source) as handle:
                return hashlib.file_digest(handle, "sha256").hexdigest()
        return self.sha(source)
