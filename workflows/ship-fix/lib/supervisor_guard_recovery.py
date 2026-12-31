"""Persist a bounded run-wide history of unexpected supervisor guard exits."""

from datetime import datetime, timezone
from pathlib import Path
import os
import re


def inspect(contract_path, contract_hash, *, workflow, journal, runtime, inherited_policy=()):
    contract = Path(contract_path)
    guarded = workflow.state.guard_excluded_paths(contract, inherited_policy, pinned=bool(inherited_policy))
    workflow.require(journal.file_sha256(guarded if inherited_policy else guarded.resolve()) == contract_hash,
                     "Supervisor contract changed")
    value = workflow.contract(str(contract), inherited_policy=inherited_policy, expected_sha256=contract_hash)
    workflow.require(workflow.guarded_sha(contract, value) == contract_hash, "Supervisor contract changed")
    limit = value.get("autonomy", {}).get("technical_retries")
    workflow.require(type(limit) is int and limit >= 0, "Invalid supervisor guard recovery")
    directory = workflow.guarded_resolve(contract.parent.absolute(), value) / "operations/supervisor-guard-recovery"
    runtime.guard(contract, [directory], inherited_policy=inherited_policy, expected_sha256=contract_hash)
    if workflow.guarded_exists(directory, value):
        with workflow.state.open_directory(directory) as descriptor:
            names = sorted(os.listdir(descriptor))
    else:
        names = []
    matches = []
    for name in names:
        if re.fullmatch(r"\.operation-[0-9a-f]{32}\.tmp", name):
            continue
        match = re.fullmatch(r"attempt-([1-9][0-9]*)\.json", name)
        workflow.require(match is not None, "Unexpected supervisor guard recovery artifact")
        matches.append((int(match.group(1)), directory / name))
    matches.sort()
    workflow.require([number for number, _ in matches] == list(range(1, len(matches) + 1)),
                     "Supervisor guard recovery history has a gap")
    previous, previous_time = None, None
    for number, path in matches:
        runtime.guard(contract, [path], inherited_policy=inherited_policy, expected_sha256=contract_hash)
        item, digest = journal.read(path)
        workflow.require(isinstance(item, dict) and set(item) == {"schema_version", "run_id", "contract_sha256", "attempt",
                         "previous_sha256", "exit_code", "at"} and item.get("schema_version") == 1
                         and item.get("run_id") == value["run_id"] and item.get("contract_sha256") == contract_hash
                         and item.get("attempt") == number and item.get("previous_sha256") == previous
                         and type(item.get("exit_code")) is int, "Supervisor guard recovery history changed")
        at = workflow.timestamp(item["at"])
        workflow.require(at <= datetime.now(timezone.utc) and (previous_time is None or at >= previous_time),
                         "Supervisor guard recovery chronology changed")
        previous, previous_time = digest, at
    workflow.require(workflow.guarded_sha(contract, value) == contract_hash, "Supervisor contract changed")
    return {"attempts": len(matches), "limit": limit, "previous_sha256": previous, "directory": str(directory)}


def record(contract_path, contract_hash, exit_code, *, workflow, journal, runtime, inherited_policy=()):
    contract = Path(contract_path)
    guarded = workflow.state.guard_excluded_paths(contract, inherited_policy, pinned=bool(inherited_policy))
    workflow.require(journal.file_sha256(guarded if inherited_policy else guarded.resolve()) == contract_hash,
                     "Supervisor contract changed")
    value = workflow.contract(str(contract), inherited_policy=inherited_policy, expected_sha256=contract_hash)
    workflow.require(type(exit_code) is int, "Invalid supervisor guard recovery exit code")
    history = inspect(contract, contract_hash, workflow=workflow, journal=journal, runtime=runtime,
                      inherited_policy=inherited_policy)
    directory = Path(history["directory"])
    with workflow.state.open_directory(directory, create=True):
        pass
    number, limit, previous = history["attempts"] + 1, history["limit"], history["previous_sha256"]
    path = directory / ("attempt-" + str(number) + ".json")
    item = {"schema_version": 1, "run_id": value["run_id"], "contract_sha256": contract_hash,
            "attempt": number, "previous_sha256": previous, "exit_code": exit_code,
            "at": datetime.now(timezone.utc).isoformat()}
    workflow.require(workflow.guarded_sha(contract, value) == contract_hash, "Supervisor contract changed")
    journal.publish(path, item, policy_contract=str(contract), inherited_policy=inherited_policy,
                    expected_contract_sha256=contract_hash)
    workflow.require(workflow.guarded_sha(contract, value) == contract_hash, "Supervisor contract changed")
    return {"status": "running" if number <= limit else "blocked", "attempt": number, "limit": limit,
            "path": str(path), "sha256": workflow.guarded_sha(path, value)}
