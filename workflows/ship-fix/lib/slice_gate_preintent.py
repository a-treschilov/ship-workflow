"""Retire an unstarted slice gate repair with its original author and reservation."""

import hashlib
import importlib.util
import os
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_gate_preintent_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


retirement = load("preintent_retirement")


def paths(contract, identifier):
    root = Path(contract).parent
    operations = root / "operations"
    return (operations / (identifier + "-slice-gate-retired.json"), operations / (identifier + "-worker-stderr"),
            operations / (identifier + "-task.json"), operations / (identifier + "-dispatch.json"),
            operations / (identifier + "-worker-request.json"), root / "telemetry" / (identifier + "-start.json"),
            root / "tasks" / (identifier + ".json"), operations / (identifier + "-role.json"))


def decision(contract, value, repo, slice_id, identifier, state_path, reservation_path, *, workflow, journal, agent, live=True):
    marker, diagnostic, task_path, dispatch_path, launch_path, start_path, artifact_path, role_path = paths(contract, identifier)
    for path in (*paths(contract, identifier), Path(state_path)):
        workflow.guard_path(path, value)
    task = agent.load_task(task_path.parent, identifier, check_live_role=False)
    dispatch, _ = journal.read(dispatch_path)
    start, _ = journal.read(start_path)
    agent.validate_dispatch(task, dispatch, start)
    previous, _ = journal.read(Path(state_path))
    state_hash = workflow.guarded_sha(state_path, value)
    source = start.get("repair_source") if isinstance(start, dict) else None
    slice_source = start.get("slice_repair_source") if isinstance(start, dict) else None
    if (task.get("contract_path") != str(contract) or task.get("role") != "implementer"
            or task.get("session_id") != previous.get("author_agent_id") or start.get("repo") != repo
            or start.get("slice_id") != slice_id or start.get("phase") != "gate-fix" or start.get("action") != "gate-fix"
            or start.get("agent_id") != previous.get("author_agent_id")
            or start.get("previous_state_path") != str(state_path) or start.get("previous_state_sha256") != state_hash
            or start.get("gate_reservation_state_path") != str(reservation_path)
            or start.get("gate_reservation_state_sha256") != workflow.guarded_sha(reservation_path, value)
            or not isinstance(source, dict) or source.get("contract_sha256") != workflow.guarded_sha(contract, value)
            or not isinstance(source.get("manifest"), dict) or not isinstance(slice_source, dict)):
        raise ValueError("Unstarted slice repair lacks its author, review or source binding")
    launch, _ = journal.read(launch_path)
    expected = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                "policy_contract": str(contract)}
    if not journal.worker_launch_matches(launch, expected, launch_path, inherited_policy=value.get("_read_policy", ()), expected_sha256=value.get("_expected_contract_sha256"), live=live):
        raise ValueError("Slice repair launch differs from its task")
    with journal.open_regular(diagnostic) as handle:
        if not handle.read():
            raise ValueError("Slice repair launch has no failure diagnostic")
    captured = source["manifest"]
    if (not isinstance(captured.get("files"), dict) or captured.get("fingerprint") != workflow.state.digest(
            {key: captured[key] for key in ("repo_path", "head", "files")})):
        raise ValueError("Invalid unstarted slice repair source observation")
    return {"schema_version": 1, "phase_id": identifier, "state_path": str(state_path), "state_sha256": state_hash,
            "source": captured, "slice_source": slice_source, "phase_start_sha256": journal.file_sha256(start_path),
            "task_sha256": journal.file_sha256(task_path), "dispatch_sha256": journal.file_sha256(dispatch_path),
            "launch_sha256": journal.file_sha256(launch_path), "diagnostic_sha256": journal.file_sha256(diagnostic),
            "artifact_task_sha256": journal.file_sha256(artifact_path), "role_sha256": journal.file_sha256(role_path)}


def record(contract, value, repo, slice_id, identifier, state_path, reservation_path, *, workflow, journal, agent):
    marker, _, task_path, *_ = paths(contract, identifier)
    def observe():
        task = agent.load_task(task_path.parent, identifier, check_live_role=False)
        for lock in task["locks"]:
            workflow.guard_path(Path(lock["path"]), value)
        deadline = journal.autonomous_deadline(str(contract))
        descriptors = journal.acquire_repository_locks(task["locks"], deadline=deadline.isoformat() if deadline else None)
        try:
            events = workflow.history(Path(contract).parent / repo / "slices" / slice_id, value)
            workflow.require(events and str(events[-1][1]) == str(state_path)
                             and events[-1][2].get("status") in {"implemented", "edited-unverified", "accepted"},
                             "Slice gate repair state changed")
            repo_events = workflow.history(Path(contract).parent / repo, value)
            workflow.require(repo_events and str(repo_events[-1][1]) == str(reservation_path),
                             "Slice gate reservation changed")
            workflow.audit_slice_history(str(contract), repo, slice_id, strict=True)
            workflow.validate_history(str(contract), repo)
            agent.verify_repair_source(task)
            return decision(contract, value, repo, slice_id, identifier, state_path, reservation_path,
                            workflow=workflow, journal=journal, agent=agent)
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
    return retirement.record(contract, value, identifier, marker, observe, workflow=workflow, journal=journal)


def validate(contract, value, repo, slice_id, identifier, state_path, reservation_path, *, workflow, journal, agent, live=True):
    marker, *_ = paths(contract, identifier)
    workflow.guard_path(marker, value)
    saved, _ = journal.read(marker)
    if saved != decision(contract, value, repo, slice_id, identifier, state_path, reservation_path,
                         workflow=workflow, journal=journal, agent=agent, live=live):
        raise ValueError("Slice repair launch retry evidence changed")
    if live:
        status = agent.inspect(Path(contract).parent / "operations", identifier).get("status")
        if status == "running":
            raise BlockingIOError("Slice repair worker lock is busy")
        if status != "absent":
            raise ValueError("Slice repair worker is not confirmed absent")
    return list(map(str, paths(contract, identifier))) + retirement.binding_paths(contract, value, identifier, workflow=workflow, journal=journal)
