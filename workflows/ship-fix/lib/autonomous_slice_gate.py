"""Capture and validate the whole-repository gate after slice acceptance."""

import importlib.util
import os
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_slice_gate_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


repository_review = load("autonomous_review")
workflow = repository_review.workflow
journal = repository_review.journal
runtime = repository_review.phase.agent_operation.runtime_access


def advance(project_root, contract_path, repo):
    """Produce a source-bound slice gate; the caller holds the scheduler lock."""
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Slice gate requires absolute project and contract paths")
    value = workflow.contract(str(contract))
    schedule = value.get("slice_schedules", {}).get(repo, {}).get("path")
    selected, _ = workflow.checked_slice_schedule(value, repo, schedule)
    events = workflow.history(contract.parent / repo, value)
    if not events or events[-1][2].get("status") != "ready" or events[0][2].get("status") != "initialized":
        raise ValueError("Slice gate requires its repository's initialized and ready states")
    workflow.validate_history(str(contract), repo)
    ready = events[-1][2]
    ready_hash = workflow.guarded_sha(events[-1][1], value)
    initial = events[0][2]["source_manifest"]
    if ready.get("scope_amendment_path") or value.get("original_review_base"):
        raise ValueError("Slice gate requires explicit handling for carried or amended repository scope")
    directory = contract.parent / repo / "slice-gates"
    operations = contract.parent / "operations"
    runtime.guard(contract, [project, directory, operations, Path(initial), Path(value["repo_paths"][repo])])
    with workflow.state.open_directory(operations, create=True):
        pass
    locks = journal.repository_locks.paths([value["repo_paths"][repo]], write=False)
    deadline = journal.autonomous_deadline(str(contract))
    acquired = journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None)
    try:
        after = workflow.history(contract.parent / repo, value)
        if (not after or after[-1][1] != events[-1][1] or after[-1][2] != ready
                or workflow.guarded_sha(after[-1][1], value) != ready_hash):
            raise ValueError("Repository state changed before slice gate capture")
        slices = {}
        touched = set()
        for item in selected["slices"]:
            identifier = item["id"]
            history = workflow.history(contract.parent / repo / "slices" / identifier, value)
            if not history or history[-1][2].get("status") != "accepted":
                raise ValueError("Slice is not accepted: " + identifier)
            path, event = history[-1][1:]
            slices[identifier] = workflow.guarded_sha(path, value)
            touched.update(event["touched"])
        scope = sorted(touched | set(ready.get("source_scope", [])))
        captured = workflow.state.capture(value["repo_paths"][repo], scope, ready.get("excludes", []),
                                          workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
        source = directory / ("source-" + captured["fingerprint"] + ".json")
        identity = workflow.state.digest({"source": captured["fingerprint"], "slices": slices,
            "schedule": workflow.guarded_sha(schedule, value), "initial": workflow.guarded_sha(initial, value),
            "repo_state": ready_hash})
        gate = directory / ("gate-" + identity + ".json")
        runtime.guard(contract, [source, gate])
        with workflow.state.open_directory(directory, create=True):
            pass
        try:
            journal.publish(source, captured, policy_contract=str(contract))
        except FileExistsError:
            existing, _ = journal.read(source)
            if existing != captured:
                raise ValueError("Existing slice gate source differs from the current source")
        if not repository_review.phase.artifact_exists(gate):
            repository_review.helper(project, "slice-gate", "--contract", contract, "--repo", repo, "--schedule",
                                     schedule, "--initial", initial, "--manifest", source, "--out", gate)
        else:
            recorded, _ = journal.read(gate)
            expected = workflow.prepare_slice_gate(str(contract), repo, schedule, initial, str(source))
            if recorded != expected:
                raise ValueError("Existing slice gate differs from the current source")
        after = workflow.history(contract.parent / repo, value)
        if (not after or after[-1][1] != events[-1][1] or after[-1][2] != ready
                or workflow.guarded_sha(after[-1][1], value) != ready_hash):
            raise ValueError("Repository state changed during slice gate capture")
        for identifier, digest in slices.items():
            current = workflow.history(contract.parent / repo / "slices" / identifier, value)
            if not current or workflow.guarded_sha(current[-1][1], value) != digest:
                raise ValueError("Slice state changed during slice gate capture")
        return {"status": "slice-gate-passed", "gate_path": str(gate), "source_manifest": str(source)}
    finally:
        for fd in reversed(acquired):
            os.close(fd)
