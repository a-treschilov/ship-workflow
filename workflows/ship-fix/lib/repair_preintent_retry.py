"""Retire an unstarted review repair while preserving its author and source."""

import hashlib
import importlib.util
import os
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_repair_preintent_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


retirement = load("preintent_retirement")


def paths(contract, repo, identifier):
    root = Path(contract).parent
    operations = root / "operations"
    return (operations / (identifier + "-repair-retired.json"), operations / (identifier + "-worker-stderr"),
            operations / (identifier + "-task.json"), operations / (identifier + "-dispatch.json"),
            operations / (identifier + "-worker-request.json"), root / "telemetry" / (identifier + "-start.json"),
            root / "tasks" / (identifier + ".json"), operations / (identifier + "-role.json"),
            root / repo / "author" / identifier / "repair-plan.json")


def decision(contract, value, repo, identifier, state_path, *, workflow, journal, agent, live=True):
    marker, diagnostic, task_path, dispatch_path, launch_path, start_path, artifact_path, role_path, plan_path = paths(contract, repo, identifier)
    for path in (*paths(contract, repo, identifier), Path(state_path)):
        workflow.guard_path(path, value)
    task = agent.load_task(task_path.parent, identifier, check_live_role=False)
    dispatch, _ = journal.read(dispatch_path)
    start, _ = journal.read(start_path)
    agent.validate_dispatch(task, dispatch, start)
    previous, _ = journal.read(Path(state_path))
    state_hash = workflow.guarded_sha(state_path, value)
    source = start.get("repair_source") if isinstance(start, dict) else None
    original_author = previous.get("current_author_agent_id") or previous.get("original_agent_id")
    if (task.get("contract_path") != str(contract) or task.get("role") != "implementer"
            or start.get("repo") != repo or start.get("phase") != "review-fix" or start.get("action") != "review-fix"
            or start.get("slice_id") is not None or start.get("agent_id") != original_author
            or start.get("round") != previous.get("latest_review_round") or start.get("previous_state_path") != str(state_path)
            or start.get("previous_state_sha256") != state_hash or not isinstance(source, dict)
            or source.get("contract_sha256") != workflow.guarded_sha(contract, value)
            or not isinstance(source.get("manifest"), dict)):
        raise ValueError("Unstarted repair does not bind the reviewed state and original author")
    launch, _ = journal.read(launch_path)
    expected = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                "policy_contract": str(contract)}
    if not journal.worker_launch_matches(launch, expected, launch_path, inherited_policy=value.get("_read_policy", ()), expected_sha256=value.get("_expected_contract_sha256"), live=live):
        raise ValueError("Repair launch differs from its original task")
    with journal.open_regular(diagnostic) as handle:
        if not handle.read():
            raise ValueError("Repair launch has no failure diagnostic")
    reference = source.get("review_repair_retry")
    if reference is not None:
        if not isinstance(reference, dict) or set(reference) != {"path", "sha256"}:
            raise ValueError("Invalid prior repair retry reference")
        workflow.guard_path(Path(reference["path"]), value)
        prior, _ = journal.read(Path(reference["path"]))
        if workflow.guarded_sha(reference["path"], value) != reference["sha256"]:
            raise ValueError("Prior repair retry changed")
        scope, source_scope = prior.get("scope"), prior.get("source_scope")
    else:
        scope, source_scope = previous.get("scope"), previous.get("source_scope")
    captured = source["manifest"]
    if (not isinstance(scope, list) or not isinstance(source_scope, list) or not isinstance(captured.get("files"), dict)
            or captured.get("fingerprint") != workflow.state.digest({key: captured[key] for key in ("repo_path", "head", "files")})):
        raise ValueError("Invalid unstarted repair source observation")
    return {"schema_version": 1, "phase_id": identifier, "state_path": str(state_path), "state_sha256": state_hash,
            "failure": "pre-intent", "scope": scope, "source_scope": source_scope, "source": captured,
            "phase_start_sha256": journal.file_sha256(start_path), "task_sha256": journal.file_sha256(task_path),
            "dispatch_sha256": journal.file_sha256(dispatch_path), "launch_sha256": journal.file_sha256(launch_path),
            "diagnostic_sha256": journal.file_sha256(diagnostic), "artifact_task_sha256": journal.file_sha256(artifact_path),
            "role_sha256": journal.file_sha256(role_path), "plan_sha256": journal.file_sha256(plan_path)}


def record(contract, value, repo, identifier, state_path, *, workflow, journal, agent):
    marker, _, task_path, *_ = paths(contract, repo, identifier)
    def observe():
        task = agent.load_task(task_path.parent, identifier, check_live_role=False)
        for lock in task["locks"]:
            workflow.guard_path(Path(lock["path"]), value)
        deadline = journal.autonomous_deadline(str(contract))
        descriptors = journal.acquire_repository_locks(task["locks"], deadline=deadline.isoformat() if deadline else None)
        try:
            events = workflow.history(Path(contract).parent / repo, value)
            workflow.require(events and str(events[-1][1]) == str(state_path)
                             and events[-1][2].get("status") == "needs-fix", "Reviewed state changed")
            workflow.validate_history(str(contract), repo)
            agent.verify_repair_source(task)
            return decision(contract, value, repo, identifier, state_path, workflow=workflow, journal=journal, agent=agent)
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
    return retirement.record(contract, value, identifier, marker, observe, workflow=workflow, journal=journal)


def validate(contract, value, repo, identifier, state_path, *, workflow, journal, agent, live=True):
    marker, *_ = paths(contract, repo, identifier)
    workflow.guard_path(marker, value)
    saved, _ = journal.read(marker)
    if saved != decision(contract, value, repo, identifier, state_path, workflow=workflow, journal=journal, agent=agent, live=live):
        raise ValueError("Repair launch retry evidence changed")
    if live:
        status = agent.inspect(Path(contract).parent / "operations", identifier).get("status")
        if status == "running":
            raise BlockingIOError("Repair worker lock is busy")
        if status != "absent":
            raise ValueError("Repair worker is not confirmed absent")
    return list(map(str, paths(contract, repo, identifier))) + retirement.binding_paths(contract, value, identifier, workflow=workflow, journal=journal)
