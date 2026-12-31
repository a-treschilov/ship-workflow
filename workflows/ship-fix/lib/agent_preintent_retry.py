"""Reconcile read-only agent workers that failed before operation intent."""

import hashlib
import importlib.util
from pathlib import Path


spec = importlib.util.spec_from_file_location("ship_preintent_retirement", Path(__file__).with_name("preintent_retirement.py"))
retirement = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retirement)


def paths(contract, identifier):
    operations = Path(contract).parent / "operations"
    return (operations / (identifier + "-phase-retry.json"), operations / (identifier + "-worker-stderr"),
            operations / (identifier + "-task.json"), operations / (identifier + "-dispatch.json"),
            operations / (identifier + "-worker-request.json"),
            Path(contract).parent / "telemetry" / (identifier + "-start.json"))


def decision(contract, value, repo, identifier, state_hash, *, workflow, journal, agent, slice_id=None, live=True):
    marker, diagnostic, task_path, declaration_path, launch_path, start_path = paths(contract, identifier)
    for path in (marker, diagnostic, task_path, declaration_path, launch_path, start_path):
        workflow.guard_path(path, value)
    # load_task validates the frozen role before returning. Apply the caller's
    # inherited policy before that validation can read the snapshot.
    workflow.guard_path(task_path.parent / (identifier + "-role.json"), value)
    task = agent.load_task(task_path.parent, identifier, check_live_role=False)
    declaration, _ = journal.read(declaration_path)
    start, _ = journal.read(start_path)
    agent.validate_dispatch(task, declaration, start)
    review = identifier.startswith(("auto-review-", "auto-slice-review-"))
    expected_role, expected_phase = ("reviewer", "review") if review else ("plan-checker", "checker")
    if (task.get("contract_path") != str(contract) or task.get("role") != expected_role
            or start.get("repo") != repo or start.get("phase") != expected_phase or start.get("slice_id") != slice_id
            or start.get("previous_state_sha256") != state_hash or start.get("review_source_policy") != "bound"):
        raise ValueError("Read-only agent retry does not bind its original source state")
    expected = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                "policy_contract": str(contract)}
    launch, _ = journal.read(launch_path)
    if not journal.worker_launch_matches(launch, expected, launch_path, inherited_policy=value.get("_read_policy", ()), expected_sha256=value.get("_expected_contract_sha256"), live=live):
        raise ValueError("Read-only agent worker launch differs from its task")
    with journal.open_regular(diagnostic) as handle:
        if not handle.read():
            raise ValueError("Read-only agent worker has no failure diagnostic")
    return {"schema_version": 1, "phase_id": identifier, "state_sha256": state_hash,
            "task_sha256": journal.file_sha256(task_path), "declaration_sha256": journal.file_sha256(declaration_path),
            "start_sha256": journal.file_sha256(start_path), "launch_sha256": journal.file_sha256(launch_path),
            "diagnostic_sha256": journal.file_sha256(diagnostic)}


def record(contract, value, repo, identifier, state_hash, *, workflow, journal, agent, slice_id=None):
    marker, *_ = paths(contract, identifier)
    return retirement.record(contract, value, identifier, marker,
        lambda: decision(contract, value, repo, identifier, state_hash, workflow=workflow, journal=journal, agent=agent,
                         slice_id=slice_id),
        workflow=workflow, journal=journal)


def validate(contract, value, repo, identifier, state_hash, *, workflow, journal, agent, slice_id=None, live=True):
    marker, *_ = paths(contract, identifier)
    workflow.guard_path(marker, value)
    stored, _ = journal.read(marker)
    if stored != decision(contract, value, repo, identifier, state_hash, workflow=workflow, journal=journal, agent=agent,
                          slice_id=slice_id, live=live):
        raise ValueError("Read-only agent worker retry evidence changed")
    if live:
        status = agent.inspect(Path(contract).parent / "operations", identifier).get("status")
        if status == "running":
            raise BlockingIOError("Read-only agent worker lock is busy")
        if status != "absent":
            raise ValueError("Read-only agent worker is not confirmed absent")
    return list(map(str, paths(contract, identifier))) + retirement.binding_paths(
        contract, value, identifier, workflow=workflow, journal=journal)
