"""Retire a gate worker that failed before recording an operation intent."""

import importlib.util
from pathlib import Path


spec = importlib.util.spec_from_file_location("ship_preintent_retirement", Path(__file__).with_name("preintent_retirement.py"))
retirement = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retirement)
spec = importlib.util.spec_from_file_location("ship_check_retry", Path(__file__).with_name("preflight_preintent_retry.py"))
check_retry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_retry)


def paths(contract, identifier):
    operations = Path(contract).parent / "operations"
    return (operations / (identifier + "-gate-retry.json"), operations / (identifier + "-worker-stderr"),
            operations / (identifier + "-gate-task.json"), operations / (identifier + "-worker-request.json"))


def decision(contract, value, repo, identifier, state_hash, *, workflow, journal, live=True):
    return check_retry.decision_for(contract, value, repo, identifier, state_hash, paths(contract, identifier), None,
                                    workflow=workflow, journal=journal, live=live)


def record(contract, value, repo, identifier, state_hash, *, workflow, journal):
    marker, *_ = paths(contract, identifier)
    return retirement.record(contract, value, identifier, marker,
        lambda: decision(contract, value, repo, identifier, state_hash, workflow=workflow, journal=journal),
        workflow=workflow, journal=journal)


def validate(contract, value, repo, identifier, state_hash, *, workflow, journal, live=True):
    marker, *_ = paths(contract, identifier)
    workflow.guard_path(marker, value)
    stored, _ = journal.read(marker)
    if stored != decision(contract, value, repo, identifier, state_hash, workflow=workflow, journal=journal, live=live):
        raise ValueError("Gate worker retry evidence changed")
    if live:
        status = journal.inspect(Path(contract).parent / "operations", identifier).get("status")
        if status == "running":
            raise BlockingIOError("Gate worker lock is busy")
        if status != "absent":
            raise ValueError("Gate worker is not confirmed absent")
    return list(map(str, paths(contract, identifier))) + retirement.binding_paths(
        contract, value, identifier, workflow=workflow, journal=journal)
