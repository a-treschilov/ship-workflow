"""Retire a confirmed unstarted slice author without losing its source binding."""

from datetime import datetime, timezone
import hashlib
import importlib.util
import os
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_preintent_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


retirement = load("preintent_retirement")


def paths(contract, identifier):
    root = Path(contract).parent
    operations = root / "operations"
    return (operations / (identifier + "-slice-author-retired.json"), operations / (identifier + "-worker-stderr"),
            operations / (identifier + "-task.json"), operations / (identifier + "-dispatch.json"),
            operations / (identifier + "-worker-request.json"), root / "telemetry" / (identifier + "-start.json"),
            root / "tasks" / (identifier + ".json"), operations / (identifier + "-role.json"))


def decision(contract, value, repo, slice_id, identifier, touched, allowed, at, *, workflow, journal, agent, live=True):
    marker, diagnostic, task_path, dispatch_path, launch_path, start_path, artifact_path, role_path = paths(contract, identifier)
    for path in paths(contract, identifier):
        workflow.guard_path(path, value)
    task = agent.load_task(task_path.parent, identifier, check_live_role=False)
    dispatch, _ = journal.read(dispatch_path)
    start, _ = journal.read(start_path)
    agent.validate_dispatch(task, dispatch, start)
    observation = start.get("slice_author_source") if isinstance(start, dict) else None
    if (task.get("contract_path") != str(contract) or task.get("role") != "implementer"
            or task.get("session_id") is not None or start.get("repo") != repo
            or start.get("slice_id") != slice_id or start.get("phase") != "implement"
            or not isinstance(observation, dict) or not isinstance(touched, list)
            or touched != sorted(set(touched)) or not isinstance(allowed, list) or allowed != sorted(set(allowed))
            or not set(touched) <= set(allowed) or workflow.timestamp(at) < workflow.timestamp(start["at"])):
        raise ValueError("Unstarted slice author lacks its original source binding")
    launch, _ = journal.read(launch_path)
    expected = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                "policy_contract": str(contract)}
    if not journal.worker_launch_matches(launch, expected, launch_path, inherited_policy=value.get("_read_policy", ()), expected_sha256=value.get("_expected_contract_sha256"), live=live):
        raise ValueError("Slice author launch differs from its task")
    with journal.open_regular(diagnostic) as handle:
        if not handle.read():
            raise ValueError("Slice author launch lacks a failure diagnostic")
    return {"schema_version": 1, "phase_id": identifier, "at": at, "failure": "pre-intent", "touched": touched,
            "allowed_touched": allowed,
            "observation": observation, "start_sha256": journal.file_sha256(start_path),
            "task_sha256": journal.file_sha256(task_path), "dispatch_sha256": journal.file_sha256(dispatch_path),
            "launch_sha256": journal.file_sha256(launch_path), "diagnostic_sha256": journal.file_sha256(diagnostic),
            "artifact_task_sha256": journal.file_sha256(artifact_path), "role_sha256": journal.file_sha256(role_path)}


def record(contract, value, repo, slice_id, identifier, touched_path, *, workflow, journal, agent, binding):
    marker, _, task_path, _, _, start_path, _, _ = paths(contract, identifier)
    def observe():
        task = agent.load_task(task_path.parent, identifier, check_live_role=False)
        for lock in task["locks"]:
            workflow.guard_path(Path(lock["path"]), value)
        deadline = journal.autonomous_deadline(str(contract))
        descriptors = journal.acquire_repository_locks(task["locks"], deadline=deadline.isoformat() if deadline else None)
        try:
            agent.verify_repair_source(task)
            start, _ = journal.read(start_path)
            touched = workflow.scope_input(touched_path, value)
            allowed = list(touched)
            reference = start.get("slice_author_retry")
            if reference is not None:
                workflow.require(isinstance(reference, dict) and set(reference) == {"path", "sha256"}
                                 and workflow.guarded_sha(reference["path"], value) == reference["sha256"],
                                 "Slice author prior retry changed")
                prior = workflow.guarded_load(reference["path"], value)
                allowed = sorted(set(allowed) | set(load("slice_author_retry").allowed_paths(prior)))
            source = binding.observe(contract, value, repo, slice_id, workflow=workflow, allowed_touched=allowed)
            workflow.require(source == start.get("slice_author_source"), "Slice author source changed before retry")
            at = datetime.now(timezone.utc).isoformat()
            with journal.open_directory(marker.parent) as directory:
                existing = journal.exists_at(directory, marker.name)
            if existing:
                at = journal.read(marker)[0]["at"]
            return decision(contract, value, repo, slice_id, identifier, touched, allowed, at,
                            workflow=workflow, journal=journal, agent=agent)
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
    return retirement.record(contract, value, identifier, marker, observe, workflow=workflow, journal=journal)


def validate(contract, value, repo, slice_id, identifier, *, workflow, journal, agent, live=True):
    marker, *_ = paths(contract, identifier)
    workflow.guard_path(marker, value)
    saved, _ = journal.read(marker)
    if saved != decision(contract, value, repo, slice_id, identifier, saved.get("touched"), saved.get("allowed_touched"), saved.get("at"),
                         workflow=workflow, journal=journal, agent=agent, live=live):
        raise ValueError("Slice author launch retry evidence changed")
    if live:
        status = agent.inspect(Path(contract).parent / "operations", identifier).get("status")
        if status == "running":
            raise BlockingIOError("Slice author worker lock is busy")
        if status != "absent":
            raise ValueError("Slice author worker is not confirmed absent")
    return list(map(str, paths(contract, identifier))) + retirement.binding_paths(contract, value, identifier, workflow=workflow, journal=journal)
