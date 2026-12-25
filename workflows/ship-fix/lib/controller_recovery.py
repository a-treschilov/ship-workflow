"""Bound unexpected controller exceptions to immutable, state-specific retries."""

from datetime import datetime, timezone
from pathlib import Path
import os
import re


def state_anchor(contract_path, contract_hash, *, workflow, journal, inherited_policy=()):
    """Fingerprint durable lifecycle progress, never source edits or transient worker output."""
    contract = Path(contract_path)
    guarded = workflow.state.guard_excluded_paths(contract, inherited_policy, pinned=bool(inherited_policy))
    guarded = guarded if inherited_policy else guarded.resolve()
    if journal.file_sha256(guarded) != contract_hash:
        raise ValueError("Controller contract changed")
    try:
        value = workflow.contract(str(contract), inherited_policy=inherited_policy, expected_sha256=contract_hash)
        def capture():
            states = []
            for repo in value["repos"]:
                events = workflow.history(contract.parent / repo, value)
                if events:
                    workflow.validate_history(str(contract), repo, inherited_policy=inherited_policy,
                                              expected_sha256=contract_hash)
                    path = events[-1][1]
                    states.append({"repo": repo, "slice_id": None, "path": str(path), "sha256": workflow.guarded_sha(path, value)})
                binding = value.get("slice_schedules", {}).get(repo)
                if binding:
                    schedule, _ = workflow.checked_slice_schedule(value, repo, binding["path"])
                    for item in schedule["slices"]:
                        identifier = item["id"]
                        history = workflow.history(contract.parent / repo / "slices" / identifier, value)
                        if history:
                            workflow.audit_slice_history(str(contract), repo, identifier, strict=True,
                                                         inherited_policy=inherited_policy, expected_sha256=contract_hash)
                            path = history[-1][1]
                            states.append({"repo": repo, "slice_id": identifier, "path": str(path),
                                           "sha256": workflow.guarded_sha(path, value)})
            return states
        first, second = capture(), capture()
        if first != second:
            raise ValueError("Lifecycle state changed while identifying controller recovery")
        anchor = {"contract_sha256": contract_hash, "states": first, "available": True}
    except Exception:
        # A broken history must not prevent recording an exception or invent
        # progress that would reset its retry budget.
        anchor = {"contract_sha256": contract_hash, "states": [], "available": False}
    if journal.file_sha256(guarded) != contract_hash:
        raise ValueError("Controller contract changed")
    return anchor


def record(contract_path, contract_hash, error, *, workflow, journal, runtime, event_key=None, inherited_policy=()):
    """Record one error and return a bounded retry decision for its durable state."""
    contract = Path(contract_path)
    guarded = workflow.state.guard_excluded_paths(contract, inherited_policy, pinned=bool(inherited_policy))
    guarded = guarded if inherited_policy else guarded.resolve()
    raw, observed_hash = journal.read(guarded)
    if observed_hash != contract_hash or not isinstance(raw, dict):
        raise ValueError("Controller contract changed")
    autonomy = raw.get("autonomy")
    limit = autonomy.get("technical_retries") if isinstance(autonomy, dict) else None
    if type(limit) is not int or limit < 0:
        raise ValueError("Controller recovery requires a valid technical retry budget")
    if event_key is not None and (not isinstance(event_key, str) or not re.fullmatch(r"[0-9a-f]{64}", event_key)):
        raise ValueError("Invalid controller recovery event key")
    anchor = state_anchor(contract, contract_hash, workflow=workflow, journal=journal, inherited_policy=inherited_policy)
    anchor_hash = workflow.state.digest(anchor)
    directory = contract.parent / "operations/controller-recovery" / anchor_hash
    runtime.guard(contract, [directory], inherited_policy=inherited_policy, expected_sha256=contract_hash)
    policies = (*inherited_policy, *workflow.read_policy(raw))
    workflow.state.guard_excluded_paths(directory, policies, scope=True, pinned=bool(policies))
    with workflow.state.open_directory(directory, create=True) as fd:
        names = sorted(os.listdir(fd))
    matches = []
    for name in names:
        if re.fullmatch(r"\.operation-[0-9a-f]{32}\.tmp", name):
            continue
        matched = re.fullmatch(r"attempt-([1-9][0-9]*)\.json", name)
        if not matched:
            raise ValueError("Unexpected controller recovery artifact")
        matches.append((int(matched.group(1)), directory / name))
    matches.sort()
    if [number for number, _ in matches] != list(range(1, len(matches) + 1)):
        raise ValueError("Controller recovery history has a gap")
    previous_hash = None
    previous_time = None
    found = None
    message = str(error).strip() or type(error).__name__
    exception_type = type(error).__module__ + "." + type(error).__qualname__
    for number, path in matches:
        runtime.guard(contract, [path], inherited_policy=inherited_policy, expected_sha256=contract_hash)
        item, digest = journal.read(path)
        required = {"schema_version", "run_id", "contract_sha256", "anchor", "anchor_sha256", "attempt",
                    "previous_sha256", "exception_type", "message", "at"}
        if (not isinstance(item, dict) or set(item) not in (required, required | {"event_key"})
                or item.get("schema_version") != 1 or item.get("run_id") != raw.get("run_id")
                or item.get("contract_sha256") != contract_hash or item.get("anchor") != anchor
                or item.get("anchor_sha256") != anchor_hash or item.get("attempt") != number
                or item.get("previous_sha256") != previous_hash or not isinstance(item.get("message"), str)
                or not isinstance(item.get("exception_type"), str) or not item["exception_type"]
                or ("event_key" in item and (not isinstance(item["event_key"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", item["event_key"])))
                or len(item["message"]) > 4000):
            raise ValueError("Controller recovery history changed")
        at = workflow.timestamp(item["at"])
        if at > datetime.now(timezone.utc) or (previous_time is not None and at < previous_time):
            raise ValueError("Controller recovery chronology changed")
        previous_time = at
        previous_hash = digest
        if event_key is not None and item.get("event_key") == event_key:
            if found is not None or item["message"] != message[:4000] or item["exception_type"] != exception_type:
                raise ValueError("Conflicting controller recovery event")
            found = (number, path)
    if found is not None:
        number, path = found
        if journal.file_sha256(guarded) != contract_hash:
            raise ValueError("Controller contract changed")
        used = len(matches)
        return {"status": "running" if used <= limit else "blocked", "stage": "controller-recovery",
                "reason": message if used > limit else "Retrying controller step after: " + message,
                "controller_recovery_path": str(path), "controller_retries_used": min(used, limit),
                "controller_retries_limit": limit}
    number = len(matches) + 1
    path = directory / ("attempt-" + str(number) + ".json")
    runtime.guard(contract, [path], inherited_policy=inherited_policy, expected_sha256=contract_hash)
    record = {"schema_version": 1, "run_id": raw.get("run_id"), "contract_sha256": contract_hash,
              "anchor": anchor, "anchor_sha256": anchor_hash, "attempt": number, "previous_sha256": previous_hash,
              "exception_type": exception_type, "message": message[:4000],
              "at": datetime.now(timezone.utc).isoformat()}
    if event_key is not None:
        record["event_key"] = event_key
    if journal.file_sha256(guarded) != contract_hash:
        raise ValueError("Controller contract changed")
    journal.publish(path, record, policy_contract=str(contract), inherited_policy=inherited_policy,
                    expected_contract_sha256=contract_hash)
    if journal.file_sha256(guarded) != contract_hash:
        raise ValueError("Controller contract changed")
    return {"status": "running" if number <= limit else "blocked", "stage": "controller-recovery",
            "reason": message if number > limit else "Retrying controller step after: " + message,
            "controller_recovery_path": str(path), "controller_retries_used": min(number, limit),
            "controller_retries_limit": limit}


def record_restart(config, reference, new_pid, *, workflow, journal, runtime, inherited_policy=()):
    contract = Path(config["contract_path"])
    directory = contract.parent / "operations"
    if not isinstance(reference, dict) or set(reference) != {"path", "sha256"}:
        raise ValueError("Invalid controller restart reference")
    path = Path(reference["path"])
    if path.parent != directory or not re.fullmatch(r"supervisor-restart-[0-9a-f]{32}\.json", path.name):
        raise ValueError("Controller restart reference is outside its run")
    runtime.guard(contract, [path], inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
    marker, digest = journal.read(path)
    if (digest != reference["sha256"] or not isinstance(marker, dict)
            or set(marker) != {"schema_version", "run_id", "contract_sha256", "old_pid", "at"}
            or marker.get("schema_version") != 1 or marker.get("run_id") != contract.parent.name
            or marker.get("contract_sha256") != config["contract_sha256"]
            or type(marker.get("old_pid")) is not int or marker["old_pid"] <= 1 or marker["old_pid"] == new_pid
            or workflow.timestamp(marker["at"]) > datetime.now(timezone.utc)):
        raise ValueError("Controller restart reference changed")
    return record(contract, config["contract_sha256"], RuntimeError("Detached controller exited unexpectedly"),
                  workflow=workflow, journal=journal, runtime=runtime, event_key=digest,
                  inherited_policy=inherited_policy)
