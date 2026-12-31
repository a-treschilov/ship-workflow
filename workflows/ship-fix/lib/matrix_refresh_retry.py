"""Record a retry only after a read-only worker failed before publishing intent."""

import hashlib
import importlib.util
from pathlib import Path


spec = importlib.util.spec_from_file_location("ship_preintent_retirement", Path(__file__).with_name("preintent_retirement.py"))
retirement = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retirement)


def paths(contract, identifier):
    operations = Path(contract).parent / "operations"
    return (operations / (identifier + "-matrix-retry.json"),
            operations / (identifier + "-worker-stderr"),
            operations / (identifier + "-task.json"),
            Path(contract).parent / "telemetry" / (identifier + "-start.json"),
            operations / (identifier + "-worker-request.json"))


def decision(contract, value, identifier, state_hash, *, workflow, journal, live=True):
    marker, diagnostic, task, start, launch = paths(contract, identifier)
    for path in (marker, diagnostic, task, start, launch):
        workflow.guard_path(path, value)
    task_record, _ = journal.read(task)
    launch_record, _ = journal.read(launch)
    expected_launch = {"schema_version": 1, "id": identifier, "argv": task_record["argv"],
                       "cwd": task_record["cwd"], "stdin_sha256": hashlib.sha256(task_record["prompt"].encode()).hexdigest(),
                       "locks": task_record["locks"], "policy_contract": task_record["contract_path"]}
    if not journal.worker_launch_matches(launch_record, expected_launch, launch, inherited_policy=value.get("_read_policy", ()), expected_sha256=value.get("_expected_contract_sha256"), live=live):
        raise ValueError("Matrix worker launch differs from its task")
    with journal.open_regular(diagnostic) as handle:
        detail = handle.read()
    if not detail:
        raise ValueError("Matrix worker has no failure diagnostic")
    return {"schema_version": 1, "phase_id": identifier, "state_sha256": state_hash,
            "task_sha256": journal.file_sha256(task), "start_sha256": journal.file_sha256(start),
            "diagnostic_sha256": journal.file_sha256(diagnostic), "launch_sha256": journal.file_sha256(launch)}


def validate(contract, value, identifier, state_hash, *, workflow, journal, agent, live=True):
    marker, diagnostic, task, start, launch = paths(contract, identifier)
    for path in (marker, diagnostic, task, start, launch):
        workflow.guard_path(path, value)
    stored, _ = journal.read(marker)
    if stored != decision(contract, value, identifier, state_hash, workflow=workflow, journal=journal, live=live):
        raise ValueError("Matrix worker retry evidence changed")
    if live:
        observed = agent.inspect(Path(contract).parent / "operations", identifier)
        if observed.get("status") == "running":
            raise BlockingIOError("Matrix worker lock is busy")
        if observed.get("status") != "absent":
            raise ValueError("Matrix worker is not confirmed absent")
    return [str(marker), str(diagnostic), str(task), str(start), str(launch)] + retirement.binding_paths(
        contract, value, identifier, workflow=workflow, journal=journal)


def record(contract, value, identifier, state_hash, *, workflow, journal):
    marker, _, _, _, _ = paths(contract, identifier)
    return retirement.record(contract, value, identifier, marker,
        lambda: decision(contract, value, identifier, state_hash, workflow=workflow, journal=journal),
        workflow=workflow, journal=journal)
