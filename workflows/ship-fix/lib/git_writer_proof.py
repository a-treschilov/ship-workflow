"""Audit complete Git source boundaries around an unsliced repair author."""

import importlib.util
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_git_writer_proof_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


author = load("git_initial_author")
base = load("agent_implementation_proof")


def validate_unstarted(contract, value, repo, phase_id, previous, start, *, access):
    initial_path = previous.get("git_worktree_inventory_path")
    before_record = start.get("writer_git_source")
    if initial_path is None:
        access.require(before_record is None, "Unexpected Git repair source boundary")
        return []
    digest = previous.get("git_worktree_inventory_sha256")
    access.require(isinstance(before_record, dict) and previous.get("artifact_hashes", {}).get(initial_path) == digest
                   and access.guarded_sha(initial_path, value) == digest, "Git repair source binding changed")
    record, _ = base.agent.operation_journal.read(Path(initial_path))
    access.require(isinstance(record, dict) and record.get("kind") == "git-worktree-v1", "Invalid Git repair inventory")
    initial = record.get("source")
    reference = {"path": initial_path, "sha256": digest}
    before = author.verify_binding(before_record, value, repo, phase_id, access.guarded_sha(contract, value),
                                   reference, initial, state=access.state, require=access.require)
    prior, protected = base.git_recorded_source(contract, value, repo, previous, initial, digest, access=access)
    sealed = base.verify_git_protection(before_record, contract, value, repo, phase_id, protected, access=access)
    retry = start.get("repair_source", {}).get("review_repair_retry")
    decision = None
    if retry is not None:
        access.require(isinstance(retry, dict) and set(retry) == {"path", "sha256"}
                       and access.guarded_sha(retry["path"], value) == retry["sha256"], "Git repair retry reference changed")
        decision, _ = base.agent.operation_journal.read(Path(retry["path"]))
    author.require_repair_predecessor({"source": prior, "unowned_paths": protected, "protected_paths": protected}, before,
        state=access.state, read_excludes=access.repo_read_excludes(value, repo), require=access.require, decision=decision)
    author.inventory.require_scoped_projection(before, start["repair_source"]["manifest"], state=access.state,
                                                read_excludes=access.repo_read_excludes(value, repo))
    return sealed


def validate(contract, value, repo, phase_id, previous, start, end, final, *, access):
    initial_path = previous.get("git_worktree_inventory_path")
    before_record, after_record = start.get("writer_git_source"), end.get("writer_git_result")
    if before_record is None:
        access.require(end.get("writer_git_source") is None and after_record is None,
                       "Unexpected Git repair source boundary")
        return []
    digest = previous.get("git_worktree_inventory_sha256")
    access.require(isinstance(initial_path, str) and previous.get("artifact_hashes", {}).get(initial_path) == digest
                   and access.guarded_sha(initial_path, value) == digest and end.get("writer_git_source") == before_record,
                   "Git repair source binding changed")
    record, _ = base.agent.operation_journal.read(Path(initial_path))
    access.require(isinstance(record, dict) and record.get("kind") == "git-worktree-v1", "Invalid Git repair inventory")
    initial = record.get("source")
    reference = {"path": initial_path, "sha256": digest}
    contract_sha = access.guarded_sha(contract, value)
    before = author.verify_binding(before_record, value, repo, phase_id, contract_sha, reference, initial,
                                   state=access.state, require=access.require)
    after = author.verify_binding(after_record, value, repo, phase_id, contract_sha, reference, initial,
                                  state=access.state, require=access.require)
    prior, protected = base.git_recorded_source(contract, value, repo, previous, initial, digest, access=access)
    sealed = base.verify_git_protection(before_record, contract, value, repo, phase_id, protected, access=access)
    retry = start.get("repair_source", {}).get("review_repair_retry")
    decision = None
    if retry is not None:
        access.require(isinstance(retry, dict) and set(retry) == {"path", "sha256"}
                       and access.guarded_sha(retry["path"], value) == retry["sha256"], "Git repair retry reference changed")
        decision, _ = base.agent.operation_journal.read(Path(retry["path"]))
    author.require_repair_predecessor({"source": prior, "unowned_paths": protected, "protected_paths": protected}, before,
        state=access.state, read_excludes=access.repo_read_excludes(value, repo), require=access.require, decision=decision)
    author.inventory.require_scoped_projection(before, start["repair_source"]["manifest"], state=access.state,
                                                read_excludes=access.repo_read_excludes(value, repo))
    author.inventory.require_scoped_projection(after, final, state=access.state,
                                                read_excludes=access.repo_read_excludes(value, repo))
    names = access.state.PathNames(before["repo_path"], access.repo_read_excludes(value, repo))
    changed = names.changed(before, after, missing=access.state.MISSING)
    access.require(changed <= names.keys(final["files"]), "Git repair changed unregistered hidden work")
    return sealed
