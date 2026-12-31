"""Retire an unstarted slice plan-gap author against its sealed source."""

import hashlib
import importlib.util
import os
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_gap_preintent_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


retirement = load("preintent_retirement")


def paths(contract, identifier):
    root = Path(contract).parent
    operations = root / "operations"
    return (operations / (identifier + "-slice-gap-retired.json"), operations / (identifier + "-worker-stderr"),
            operations / (identifier + "-task.json"), operations / (identifier + "-dispatch.json"),
            operations / (identifier + "-worker-request.json"), root / "telemetry" / (identifier + "-start.json"),
            root / "tasks" / (identifier + ".json"), operations / (identifier + "-role.json"))


def decision(contract, value, repo, slice_id, identifier, checkpoint_path, checkpoint_sha, *, workflow, journal, agent, live=True):
    marker, diagnostic, task_path, dispatch_path, launch_path, start_path, artifact_path, role_path = paths(contract, identifier)
    for path in (*paths(contract, identifier), Path(checkpoint_path)):
        workflow.guard_path(path, value)
    task = agent.load_task(task_path.parent, identifier, check_live_role=False)
    dispatch, _ = journal.read(dispatch_path)
    start, _ = journal.read(start_path)
    agent.validate_dispatch(task, dispatch, start)
    checkpoint = workflow.guarded_load(checkpoint_path, value)
    source = start.get("repair_source") if isinstance(start, dict) else None
    if (workflow.guarded_sha(checkpoint_path, value) != checkpoint_sha or task.get("contract_path") != str(contract)
            or task.get("role") != "implementer" or task.get("session_id") != checkpoint.get("author_agent_id")
            or start.get("repo") != repo or start.get("slice_id") != slice_id
            or start.get("phase") != "review-fix" or start.get("action") != "integration-fix"
            or start.get("agent_id") != checkpoint.get("author_agent_id")
            or start.get("integration_checkpoint_path") != str(checkpoint_path)
            or start.get("integration_checkpoint_sha256") != checkpoint_sha
            or start.get("previous_state_path") != checkpoint.get("previous_state_path")
            or start.get("previous_state_sha256") != checkpoint.get("previous_state_sha256")
            or not isinstance(source, dict) or source.get("contract_sha256") != workflow.guarded_sha(contract, value)
            or not isinstance(source.get("manifest"), dict)):
        raise ValueError("Unstarted slice plan-gap lacks its original author, checkpoint or source")
    launch, _ = journal.read(launch_path)
    expected = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                "policy_contract": str(contract)}
    if not journal.worker_launch_matches(launch, expected, launch_path, inherited_policy=value.get("_read_policy", ()), expected_sha256=value.get("_expected_contract_sha256"), live=live):
        raise ValueError("Slice plan-gap launch differs from its task")
    with journal.open_regular(diagnostic) as handle:
        if not handle.read():
            raise ValueError("Slice plan-gap launch has no failure diagnostic")
    captured = source["manifest"]
    if (not isinstance(captured.get("files"), dict) or captured.get("fingerprint") != workflow.state.digest(
            {key: captured[key] for key in ("repo_path", "head", "files")})):
        raise ValueError("Invalid unstarted slice plan-gap source")
    return {"schema_version": 1, "phase_id": identifier, "checkpoint_path": str(checkpoint_path),
            "checkpoint_sha256": checkpoint_sha, "source": captured,
            "phase_start_sha256": journal.file_sha256(start_path), "task_sha256": journal.file_sha256(task_path),
            "dispatch_sha256": journal.file_sha256(dispatch_path), "launch_sha256": journal.file_sha256(launch_path),
            "diagnostic_sha256": journal.file_sha256(diagnostic), "artifact_task_sha256": journal.file_sha256(artifact_path),
            "role_sha256": journal.file_sha256(role_path)}


def record(contract, value, repo, slice_id, identifier, checkpoint_path, checkpoint_sha, *, workflow, journal, agent):
    marker, _, task_path, _, _, start_path, *_ = paths(contract, identifier)
    def observe():
        task = agent.load_task(task_path.parent, identifier, check_live_role=False)
        for lock in task["locks"]:
            workflow.guard_path(Path(lock["path"]), value)
        deadline = journal.autonomous_deadline(str(contract))
        descriptors = journal.acquire_repository_locks(task["locks"], deadline=deadline.isoformat() if deadline else None)
        try:
            agent.verify_repair_source(task)
            start, _ = journal.read(start_path)
            non_git = start.get("slice_integration_inventory")
            git = start.get("slice_git_integration_inventory")
            if (non_git is None) == (git is None):
                raise ValueError("Unstarted slice plan-gap lacks a unique full source observation")
            if git is not None:
                inventory = load("git_slice_inventory")
                original = inventory.verify_observation(git, value, repo, slice_id, identifier, contract,
                                                        checkpoint_sha, workflow=workflow)
                current = inventory.capture(value, repo, workflow=workflow)
            else:
                original = load("slice_repo_scope_reconciliation").verify_observation(
                    non_git, value, repo, slice_id, identifier, workflow.guarded_sha(contract, value), checkpoint_sha,
                    workflow=workflow)
                current = workflow.capture_non_git_inventory(value, repo)
            workflow.require(workflow.state.same_source(original, current, workflow.repo_read_excludes(value, repo)),
                             "Slice plan-gap full source changed after phase start")
            return decision(contract, value, repo, slice_id, identifier, checkpoint_path, checkpoint_sha,
                            workflow=workflow, journal=journal, agent=agent)
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
    return retirement.record(contract, value, identifier, marker, observe, workflow=workflow, journal=journal)


def validate(contract, value, repo, slice_id, identifier, checkpoint_path, checkpoint_sha, *, workflow, journal, agent, live=True):
    marker, *_ = paths(contract, identifier)
    workflow.guard_path(marker, value)
    saved, _ = journal.read(marker)
    if saved != decision(contract, value, repo, slice_id, identifier, checkpoint_path, checkpoint_sha,
                         workflow=workflow, journal=journal, agent=agent, live=live):
        raise ValueError("Slice plan-gap launch retry evidence changed")
    if live:
        status = agent.inspect(Path(contract).parent / "operations", identifier,
                               read_policy=lambda _: workflow.read_policy(value)).get("status")
        if status == "running":
            raise BlockingIOError("Slice plan-gap worker lock is busy")
        if status != "absent":
            raise ValueError("Slice plan-gap worker is not confirmed absent")
    return list(map(str, paths(contract, identifier))) + retirement.binding_paths(contract, value, identifier, workflow=workflow, journal=journal)
