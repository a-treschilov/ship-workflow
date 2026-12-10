"""Bind an initial Git slice author to its full approved source observation."""

import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("ship_git_initial_slice_inventory", Path(__file__).with_name("git_slice_inventory.py"))
inventory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inventory)


def observation(contract, value, repo, slice_id, phase_id, source, *, workflow):
    initial = inventory.genesis(contract, value, repo, workflow=workflow)
    workflow.require(isinstance(source, dict) and set(source) == {"repo_path", "head", "files", "fingerprint"}
                     and isinstance(source.get("files"), dict)
                     and source.get("fingerprint") == workflow.state.digest(
                         {key: source[key] for key in ("repo_path", "head", "files")})
                     and source["repo_path"] == initial["source"]["repo_path"]
                     and source["head"] == initial["source"]["head"], "Invalid initial Git author source")
    return {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id, "phase_id": phase_id,
            "contract_sha256": workflow.guarded_sha(contract, value),
            "genesis": {"path": initial["path"], "sha256": initial["sha256"]}, "source": source}


def verify(record, contract, value, repo, slice_id, phase_id, *, workflow):
    workflow.require(isinstance(record, dict), "Missing initial Git author source")
    expected = observation(contract, value, repo, slice_id, phase_id, record.get("source"), workflow=workflow)
    workflow.require(record == expected, "Initial Git author source changed")
    return record["source"]


def require_current(record, contract, value, repo, slice_id, phase_id, *, workflow):
    expected = verify(record, contract, value, repo, slice_id, phase_id, workflow=workflow)
    current = inventory.capture(value, repo, workflow=workflow)
    workflow.require(workflow.state.same_source(expected, current, workflow.repo_read_excludes(value, repo)),
                     "Git slice author source changed after phase start")
