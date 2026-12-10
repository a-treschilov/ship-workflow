"""Integrate accepted slices into the normal whole-repository lifecycle."""

import importlib.util
import os
from datetime import datetime, timezone
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_slice_integration_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate_step = load("autonomous_slice_gate")
integration = load("slice_integration_matrix")
workflow = gate_step.workflow
journal = gate_step.journal
runtime = gate_step.runtime


def integration_key(value, gate_hash, *, state):
    """Avoid reusing an unpublished matrix for an older set of approved additions."""
    amendments = value.get("_fix_amendments", [])
    if not amendments:
        return gate_hash
    return state.digest({"gate_sha256": gate_hash,
                         "fix_amendment_sha256s": [record["sha256"] for record in amendments]})


def publish(contract, path, value):
    try:
        journal.publish(path, value, policy_contract=str(contract))
    except FileExistsError:
        existing, _ = journal.read(path)
        if existing != value:
            raise ValueError("Existing slice integration artifact differs")


def advance(project_root, contract_path, repo):
    project, contract = Path(project_root), Path(contract_path)
    value = workflow.contract(str(contract))
    if not value.get("telemetry_policy", {}).get("agent_slice_implementation_required"):
        raise ValueError("Slice integration requires operation-bound slice authors")
    gate_result = gate_step.advance(project, contract, repo)
    gate_path = Path(gate_result["gate_path"])
    operations = contract.parent / "operations"
    deadline = journal.autonomous_deadline(str(contract))
    locks = journal.repository_locks.paths([value["repo_paths"][repo]], write=False)
    acquired = journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None)
    try:
        value = workflow.contract(str(contract))
        events = workflow.history(contract.parent / repo, value)
        if not events or events[-1][2].get("status") != "ready":
            raise ValueError("Slice integration requires the current ready repository")
        ready = events[-1][2]
        schedule = value["slice_schedules"][repo]["path"]
        gate, gate_hash = journal.read(gate_path)
        expected = workflow.prepare_slice_gate(str(contract), repo, schedule, events[0][2]["source_manifest"],
                                               gate_result["source_manifest"])
        if gate != expected:
            raise ValueError("Slice gate changed before integration")
        matrix, _ = integration.from_gate(str(contract), value, repo, str(gate_path),
                                           datetime.now(timezone.utc).isoformat(), workflow=workflow)
        scope = set(ready.get("scope", []))
        for identifier in gate["slices"]:
            scope.update(workflow.history(contract.parent / repo / "slices" / identifier, value)[-1][2]["touched"])
        directory = contract.parent / repo / "slice-integration" / integration_key(value, gate_hash, state=workflow.state)
        matrix_path, scope_path, request_path = (directory / name for name in
                                                 ("matrix.json", "scope.json", "transition-request.json"))
        runtime.guard(contract, [directory, matrix_path, scope_path, request_path, operations])
        with workflow.state.open_directory(directory, create=True):
            pass
        publish(contract, matrix_path, matrix)
        publish(contract, scope_path, sorted(scope))
        authors = gate["slice_authors"]
        request = {"status": "implemented", "source_manifest": gate_result["source_manifest"],
                   "scope_path": str(scope_path), "matrix_path": str(matrix_path), "slice_gate_path": str(gate_path),
                   "slice_authors": authors, "original_agent_id": authors[sorted(authors)[0]]}
        publish(contract, request_path, request)
        out = contract.parent / repo / ("state-" + str(len(events) + 1) + ".json")
        gate_step.repository_review.helper(project, "transition", "--contract", contract, "--repo", repo,
                                           "--file", request_path, "--out", out)
        return {"status": "implemented", "state_path": str(out), "matrix_path": str(matrix_path),
                "gate_path": str(gate_path)}
    finally:
        for fd in reversed(acquired):
            os.close(fd)
