"""Validate external STORE declarations and guarded file bindings."""

from pathlib import Path
import re


class StoreBindings:
    """Apply run-specific read exclusions to external STORE references."""

    def __init__(self, state, store, artifacts):
        self.state = state
        self.store = store
        self.artifacts = artifacts

    def excluded_guard(self, value):
        names = self.state.policy_tables(self.artifacts.read_policy(value), pinned=True)
        return lambda path: self.state.check_path_exclusions(path, names)

    def store_file(self, value, path, name):
        self.state.require(
            isinstance(name, str) and name in value.get("external_stores", {}), "Unknown external STORE"
        )
        declaration = value["external_stores"][name]
        source = self.store.absolute_path(path)
        root = self.store.absolute_path(declaration["path"])
        self.state.require(root in source.parents, "File is outside its declared STORE")
        self.excluded_guard(value)(source)
        return declaration

    def validate_store_declarations(self, value, run):
        declarations = value.get("external_stores", {})
        self.state.require(isinstance(declarations, dict), "Invalid external_stores")
        if not declarations:
            return
        protected = [run.resolve(), *(Path(path).resolve() for path in value["repo_paths"].values())]
        for name, declaration in declarations.items():
            self.state.require(re.fullmatch(r"[A-Za-z0-9_-]+", name), "Invalid STORE name")
            self.state.require(
                isinstance(declaration, dict)
                and set(declaration) == {"path", "device", "inode"}
                and type(declaration["device"]) is int
                and declaration["device"] >= 0
                and type(declaration["inode"]) is int
                and declaration["inode"] > 0,
                "Invalid STORE declaration",
            )
            root = self.store.absolute_path(declaration["path"])
            self.state.require(
                not any(self.state.same_path_prefix(root, other, pinned=True) for other in protected),
                "STORE roots must not overlap each other, a repository, or the run",
            )
            self.excluded_guard(value)(root)
            protected.append(root)

    def validate_store_roots(self, value):
        if value.get("external_stores"):
            guard = self.excluded_guard(value)
            for declaration in value["external_stores"].values():
                self.store.inspect_root(declaration, guard)
