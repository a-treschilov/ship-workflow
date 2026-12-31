"""Reconcile an amendment check worker that failed before recording intent."""

import importlib.util
from pathlib import Path


spec = importlib.util.spec_from_file_location("ship_preintent_retirement", Path(__file__).with_name("preintent_retirement.py"))
retirement = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retirement)


def paths(contract, identifier):
    directory = Path(contract).parent / "operations"
    return (directory / (identifier + "-amendment-retry.json"),
            directory / (identifier + "-worker-stderr"),
            directory / (identifier + "-amendment-task.json"),
            directory / (identifier + "-worker-request.json"))


def decision(contract, value, identifier, state_hash, *, workflow, journal, live=True):
    marker, diagnostic, task_path, launch_path = paths(contract, identifier)
    for path in (marker, diagnostic, task_path, launch_path):
        workflow.guard_path(path, value)
    task, _ = journal.read(task_path)
    launch, _ = journal.read(launch_path)
    if (not isinstance(task, dict) or task.get("id") != identifier
            or task.get("contract_path") != str(contract) or task.get("state_sha256") != state_hash):
        raise ValueError("Requirement check retry task differs from its state")
    expected = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                "stdin_sha256": None, "locks": task["locks"], "policy_contract": str(contract)}
    if not journal.worker_launch_matches(launch, expected, launch_path, inherited_policy=value.get("_read_policy", ()), expected_sha256=value.get("_expected_contract_sha256"), live=live):
        raise ValueError("Requirement check worker launch differs from its task")
    with journal.open_regular(diagnostic) as handle:
        if not handle.read():
            raise ValueError("Requirement check worker has no failure diagnostic")
    return {"schema_version": 1, "phase_id": identifier, "state_sha256": state_hash,
            "task_sha256": journal.file_sha256(task_path), "launch_sha256": journal.file_sha256(launch_path),
            "diagnostic_sha256": journal.file_sha256(diagnostic)}


def validate(contract, value, identifier, state_hash, *, workflow, journal, live=True):
    marker, _, _, _ = paths(contract, identifier)
    workflow.guard_path(marker, value)
    stored, _ = journal.read(marker)
    if stored != decision(contract, value, identifier, state_hash, workflow=workflow, journal=journal, live=live):
        raise ValueError("Requirement check retry evidence changed")
    if live:
        status = journal.inspect(Path(contract).parent / "operations", identifier).get("status")
        if status == "running":
            raise BlockingIOError("Requirement check worker lock is busy")
        if status != "absent":
            raise ValueError("Requirement check worker is not confirmed absent")
    return list(map(str, paths(contract, identifier))) + retirement.binding_paths(
        contract, value, identifier, workflow=workflow, journal=journal)


def record(contract, value, identifier, state_hash, *, workflow, journal):
    """Publish the decision under the worker lock; a live worker is never retried."""
    marker, _, _, _ = paths(contract, identifier)
    return retirement.record(contract, value, identifier, marker,
        lambda: decision(contract, value, identifier, state_hash, workflow=workflow, journal=journal),
        workflow=workflow, journal=journal)
