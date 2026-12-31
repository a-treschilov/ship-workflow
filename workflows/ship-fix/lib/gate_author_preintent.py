"""Retire a gate or plan-gap author that failed before operation intent."""

import hashlib
import importlib.util
import os
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_gate_author_preintent_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


retirement = load("preintent_retirement")


def paths(contract, repo, identifier, kind):
    root = Path(contract).parent
    operations = root / "operations"
    plan = "plan-gap-plan.json" if kind == "plan-gap" else "gate-repair-plan.json"
    return (operations / (identifier + "-gate-author-retired.json"), operations / (identifier + "-worker-stderr"),
            operations / (identifier + "-task.json"), operations / (identifier + "-dispatch.json"),
            operations / (identifier + "-worker-request.json"), root / "telemetry" / (identifier + "-start.json"),
            root / "tasks" / (identifier + ".json"), operations / (identifier + "-role.json"),
            root / repo / "author" / identifier / plan)


def decision(contract, value, repo, identifier, state_path, kind, *, workflow, journal, agent, live=True):
    marker, diagnostic, task_path, dispatch_path, launch_path, start_path, artifact_path, role_path, plan_path = paths(contract, repo, identifier, kind)
    for path in (*paths(contract, repo, identifier, kind), Path(state_path)):
        workflow.guard_path(path, value)
    task = agent.load_task(task_path.parent, identifier, check_live_role=False)
    dispatch, _ = journal.read(dispatch_path)
    start, _ = journal.read(start_path)
    agent.validate_dispatch(task, dispatch, start)
    previous, _ = journal.read(Path(state_path))
    plan, _ = journal.read(plan_path)
    state_hash = workflow.guarded_sha(state_path, value)
    source = start.get("repair_source") if isinstance(start, dict) else None
    author = previous.get("current_author_agent_id") or previous.get("original_agent_id")
    phase_name = "review-fix" if kind == "plan-gap" else "gate-fix"
    if (kind not in {"plan-gap", "gate-fix"} or task.get("contract_path") != str(contract)
            or task.get("role") != "implementer" or start.get("repo") != repo or start.get("phase") != phase_name
            or start.get("action") != kind or start.get("slice_id") is not None or start.get("agent_id") != author
            or start.get("previous_state_path") != str(state_path) or start.get("previous_state_sha256") != state_hash
            or not isinstance(source, dict) or source.get("contract_sha256") != workflow.guarded_sha(contract, value)
            or not isinstance(source.get("manifest"), dict) or not isinstance(plan, dict)
            or plan.get("state_path") != str(state_path) or plan.get("state_sha256") != state_hash):
        raise ValueError("Unstarted gate author does not bind its state, author and plan")
    launch, _ = journal.read(launch_path)
    expected = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                "policy_contract": str(contract)}
    if not journal.worker_launch_matches(launch, expected, launch_path, inherited_policy=value.get("_read_policy", ()), expected_sha256=value.get("_expected_contract_sha256"), live=live):
        raise ValueError("Gate author launch differs from its task")
    with journal.open_regular(diagnostic) as handle:
        if not handle.read():
            raise ValueError("Gate author launch has no failure diagnostic")
    captured = source["manifest"]
    if (not isinstance(captured.get("files"), dict) or captured.get("fingerprint") != workflow.state.digest(
            {key: captured[key] for key in ("repo_path", "head", "files")})):
        raise ValueError("Invalid unstarted gate author source observation")
    prior = source.get("review_repair_retry")
    if prior is None:
        scope, source_scope = previous.get("scope"), previous.get("source_scope")
    else:
        if (not isinstance(prior, dict) or set(prior) != {"path", "sha256"}
                or not isinstance(prior.get("path"), str) or not Path(prior["path"]).is_absolute()):
            raise ValueError("Invalid unstarted gate author predecessor")
        prior_path = Path(prior["path"])
        workflow.guard_path(prior_path, value)
        if workflow.guarded_sha(prior_path, value) != prior["sha256"]:
            raise ValueError("Unstarted gate author predecessor changed")
        predecessor, _ = journal.read(prior_path)
        if not isinstance(predecessor, dict) or predecessor.get("source") != captured:
            raise ValueError("Unstarted gate author predecessor source changed")
        scope, source_scope = predecessor.get("scope"), predecessor.get("source_scope")
    if not isinstance(scope, list) or not isinstance(source_scope, list):
        raise ValueError("Unstarted gate author lacks its approved scope")
    return {"schema_version": 1, "phase_id": identifier, "state_path": str(state_path), "state_sha256": state_hash,
            "kind": kind, "source": captured, "scope": scope, "source_scope": source_scope,
            "phase_start_sha256": journal.file_sha256(start_path),
            "task_sha256": journal.file_sha256(task_path), "dispatch_sha256": journal.file_sha256(dispatch_path),
            "launch_sha256": journal.file_sha256(launch_path), "diagnostic_sha256": journal.file_sha256(diagnostic),
            "artifact_task_sha256": journal.file_sha256(artifact_path), "role_sha256": journal.file_sha256(role_path),
            "plan_sha256": journal.file_sha256(plan_path)}


def record(contract, value, repo, identifier, state_path, kind, *, workflow, journal, agent):
    marker, _, task_path, *_ = paths(contract, repo, identifier, kind)
    def observe():
        task = agent.load_task(task_path.parent, identifier, check_live_role=False)
        for lock in task["locks"]:
            workflow.guard_path(Path(lock["path"]), value)
        deadline = journal.autonomous_deadline(str(contract))
        descriptors = journal.acquire_repository_locks(task["locks"], deadline=deadline.isoformat() if deadline else None)
        try:
            events = workflow.history(Path(contract).parent / repo, value)
            workflow.require(events and str(events[-1][1]) == str(state_path), "Gate repair state changed")
            workflow.validate_history(str(contract), repo)
            agent.verify_repair_source(task)
            result = decision(contract, value, repo, identifier, state_path, kind, workflow=workflow, journal=journal, agent=agent)
            previous, _ = journal.read(Path(state_path))
            workflow.require(workflow.scope_input(previous["scope_path"], value) == result["scope"]
                             and workflow.scope_input(previous["source_scope_path"], value) == result["source_scope"],
                             "Gate author scope changed before retirement")
            return result
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
    return retirement.record(contract, value, identifier, marker, observe, workflow=workflow, journal=journal)


def validate(contract, value, repo, identifier, state_path, kind, *, workflow, journal, agent, live=True):
    marker, *_ = paths(contract, repo, identifier, kind)
    workflow.guard_path(marker, value)
    saved, _ = journal.read(marker)
    expected = decision(contract, value, repo, identifier, state_path, kind, workflow=workflow, journal=journal, agent=agent, live=live)
    if isinstance(saved, dict) and "scope" not in saved and "source_scope" not in saved:
        expected = {key: item for key, item in expected.items() if key not in {"scope", "source_scope"}}
    if saved != expected:
        raise ValueError("Gate author launch retry evidence changed")
    if live:
        status = agent.inspect(Path(contract).parent / "operations", identifier).get("status")
        if status == "running":
            raise BlockingIOError("Gate author worker lock is busy")
        if status != "absent":
            raise ValueError("Gate author worker is not confirmed absent")
    return list(map(str, paths(contract, repo, identifier, kind))) + retirement.binding_paths(contract, value, identifier, workflow=workflow, journal=journal)
