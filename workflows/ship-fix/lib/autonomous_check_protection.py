"""Preserve permitted pre-existing repository files before an autonomous check."""

import importlib.util
import os
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_check_protection_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


protected = load("git_protected_baselines")


def inventory(value, repo, *, workflow):
    root = workflow.guarded_resolve(Path(value["repo_paths"][repo]).absolute(), value)
    workflow.guard_path(root / ".git", value)
    with workflow.state.open_directory(root) as directory:
        try:
            os.stat(".git", dir_fd=directory, follow_symlinks=False)
            git = True
        except FileNotFoundError:
            git = False
    return load("git_worktree_inventory" if git else "non_git_inventory")


def prepare(contract, value, repo, identifier, previous, *, workflow, journal):
    """Record current permitted files and immutable copies before the process starts."""
    contract = Path(contract)
    reader = inventory(value, repo, workflow=workflow)
    deadline = journal.autonomous_deadline(str(contract))
    snapshot = reader.capture(value["repo_paths"][repo], contract.parent, value, repo,
                              workflow=workflow, deadline=deadline)
    reader.require_scoped_projection(snapshot, workflow.event_manifest(value, repo, previous),
                                     state=workflow.state, read_excludes=workflow.repo_read_excludes(value, repo))
    reference = protected.prepare_or_reuse(contract, value, repo, identifier, snapshot, sorted(snapshot["files"]),
        workflow=workflow, journal=journal, deadline=deadline, inventory_access=reader)
    return {"source": snapshot, "baselines": reference}


def verify(contract, value, repo, identifier, checkpoint, *, workflow, journal, require_unchanged=True,
           require_complete=False):
    """Check baseline integrity and detect changes to files that existed at dispatch."""
    workflow.require(isinstance(checkpoint, dict) and set(checkpoint) == {"source", "baselines"},
                     "Invalid check protection checkpoint")
    snapshot = checkpoint["source"]
    workflow.require(isinstance(snapshot, dict) and isinstance(snapshot.get("files"), dict),
                     "Invalid check source inventory")
    deadline = journal.autonomous_deadline(str(contract))
    protected.verify(checkpoint["baselines"], contract, value, repo, identifier, snapshot,
                     sorted(snapshot["files"]), workflow=workflow, deadline=deadline)
    reader = inventory(value, repo, workflow=workflow)
    current = reader.capture(value["repo_paths"][repo], Path(contract).parent, value, repo,
                             workflow=workflow, deadline=deadline)
    if require_complete:
        workflow.require(workflow.state.same_source(snapshot, current, workflow.repo_read_excludes(value, repo)),
                         "Requirement check protection does not cover current repository files")
    names = workflow.state.PathNames(snapshot["repo_path"], workflow.repo_read_excludes(value, repo))
    changed = names.changed(snapshot, current, missing=workflow.state.MISSING)
    before = names.keys(snapshot["files"])
    damaged = sorted(changed & before)
    if require_unchanged:
        workflow.require(snapshot["head"] == current["head"] and not damaged,
                         "Requirement check changed pre-existing repository files")
    return damaged
