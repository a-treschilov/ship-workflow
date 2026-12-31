"""Record controller launches before dispatch so an uncertain launch is not repeated."""

import os
from pathlib import Path
import re


_SHA = re.compile(r"[0-9a-f]{64}\Z")
_NAME = re.compile(r"(intent|result)-([1-9][0-9]*)\.json\Z")


def _history(directory, *, journal, guard, contract_sha256, config_sha256, deadline_at):
    intents, results = {}, {}
    for name in os.listdir(directory):
        if re.fullmatch(r"\.operation-[0-9a-f]{32}\.tmp", name):
            continue
        match = _NAME.fullmatch(name)
        if match is None:
            raise ValueError("Unexpected controller launch history")
        (intents if match.group(1) == "intent" else results)[int(match.group(2))] = name
    if sorted(intents) != list(range(1, len(intents) + 1)) or not set(results) <= set(intents):
        raise ValueError("Controller launch history has a gap")
    history, previous = [], None
    for number, name in sorted(intents.items()):
        guard(name)
        intent, digest = journal.read_at(directory, name)
        if (not isinstance(intent, dict) or set(intent) != {"schema_version", "number", "contract_sha256",
                "config_sha256", "deadline_at", "previous_result_sha256", "status_sha256"}
                or intent.get("schema_version") != 1 or intent.get("number") != number
                or intent.get("contract_sha256") != contract_sha256 or intent.get("config_sha256") != config_sha256
                or intent.get("deadline_at") != deadline_at or intent.get("previous_result_sha256") != previous
                or (intent.get("status_sha256") is not None and
                    (not isinstance(intent["status_sha256"], str) or _SHA.fullmatch(intent["status_sha256"]) is None))):
            raise ValueError("Controller launch intent changed")
        result, result_sha = None, None
        if number in results:
            guard(results[number])
            result, result_sha = journal.read_at(directory, results[number])
            fields = {"schema_version", "number", "intent_sha256", "pid", "outcome"}
            if (not isinstance(result, dict) or set(result) not in (fields, fields | {"status_sha256"}, fields | {"recovery"})
                    or result.get("schema_version") != 1 or result.get("number") != number
                    or result.get("intent_sha256") != digest or result.get("outcome") not in {"started", "cancelled", "failed", "reconciled"}
                    or (result.get("outcome") in {"failed", "reconciled"} and result.get("pid") is not None)
                    or (result.get("outcome") == "started" and (type(result.get("pid")) is not int or result["pid"] <= 1))
                    or (result.get("outcome") == "cancelled" and result.get("pid") is not None
                        and (type(result.get("pid")) is not int or result["pid"] <= 1))
                    or (result.get("outcome") == "reconciled" and (set(result) != fields | {"status_sha256"}
                        or not isinstance(result.get("status_sha256"), str) or _SHA.fullmatch(result["status_sha256"]) is None
                        or result["status_sha256"] == intent["status_sha256"]))
                    or (result.get("outcome") == "failed" and (set(result) != fields | {"recovery"}
                        or not isinstance(result.get("recovery"), dict)))
                    or (result.get("outcome") in {"started", "cancelled"} and set(result) != fields)):
                raise ValueError("Controller launch result changed")
        elif number != len(intents):
            raise ValueError("A later controller launch follows an unconfirmed launch")
        history.append((intent, digest, result, result_sha))
        previous = result_sha
    return history


def observe(path, *, workflow, journal, guard, contract_sha256, config_sha256, deadline_at, status_sha256, reconcile=False):
    """Report whether the last launch has a later controller result."""
    try:
        with workflow.state.open_directory(Path(path)) as directory:
            history = _history(directory, journal=journal, guard=guard, contract_sha256=contract_sha256,
                               config_sha256=config_sha256, deadline_at=deadline_at)
    except FileNotFoundError:
        return {"status": "absent"}
    if not history:
        return {"status": "absent"}
    intent, digest, result, _ = history[-1]
    if result is None:
        if reconcile and status_sha256 is not None and intent["status_sha256"] != status_sha256:
            return {"status": "settled", "intent_sha256": digest}
        return {"status": "uncertain", "reason": "Previous controller launch is unconfirmed",
                "intent_sha256": digest, "intent_path": str(Path(path) / ("intent-" + str(intent["number"]) + ".json"))}
    if result["outcome"] in {"cancelled", "failed"}:
        return {"status": result["outcome"], "intent_sha256": digest,
                **({"recovery": result["recovery"]} if result["outcome"] == "failed" else {})}
    if result["outcome"] == "reconciled":
        return {"status": "settled", "intent_sha256": digest}
    if intent["status_sha256"] == status_sha256:
        return {"status": "uncertain", "reason": "Controller has no new recorded result after its previous launch",
                "intent_sha256": digest, "intent_path": str(Path(path) / ("intent-" + str(intent["number"]) + ".json"))}
    return {"status": "settled", "intent_sha256": digest}


def reserve(path, *, workflow, journal, guard, verify, contract_sha256, config_sha256, deadline_at, status_sha256, reconcile=False):
    """Publish the intent before spawning while the caller holds controller locks."""
    path = Path(path)
    with workflow.state.open_directory(path, create=True) as directory:
        history = _history(directory, journal=journal, guard=guard, contract_sha256=contract_sha256,
                           config_sha256=config_sha256, deadline_at=deadline_at)
        if (history and history[-1][2] is None and
                (not reconcile or status_sha256 is None or history[-1][0]["status_sha256"] == status_sha256)):
            raise ValueError("Previous controller launch is unconfirmed; reconciliation is required")
        if history and history[-1][2] is None:
            intent, digest, _, _ = history[-1]
            result = {"schema_version": 1, "number": intent["number"], "intent_sha256": digest, "pid": None,
                      "outcome": "reconciled", "status_sha256": status_sha256}
            name = "result-" + str(intent["number"]) + ".json"
            journal.publish_at(directory, name, result, guard=guard, before_link=verify)
            verify()
            _, result_sha = journal.read_at(directory, name)
            history[-1] = (intent, digest, result, result_sha)
        if (history and history[-1][2]["outcome"] == "failed"
                and history[-1][2]["recovery"].get("status") != "running"):
            raise ValueError("Controller launch retry budget exhausted")
        if history and history[-1][2]["outcome"] == "started" and history[-1][0]["status_sha256"] == status_sha256:
            raise ValueError("Controller has no new recorded result after its previous launch")
        number = len(history) + 1
        intent = {"schema_version": 1, "number": number, "contract_sha256": contract_sha256,
                  "config_sha256": config_sha256, "deadline_at": deadline_at,
                  "previous_result_sha256": history[-1][3] if history else None, "status_sha256": status_sha256}
        name = "intent-" + str(number) + ".json"
        journal.publish_at(directory, name, intent, guard=guard, before_link=verify)
        verify()
        _, digest = journal.read_at(directory, name)
        return {"number": number, "intent_sha256": digest}


def confirm(path, reference, pid, *, workflow, journal, guard, verify, outcome="started", recovery=None):
    """Record a delivered configuration or a child stopped before delivery."""
    if (not isinstance(reference, dict) or set(reference) != {"number", "intent_sha256"}
            or type(reference["number"]) is not int or reference["number"] < 1
            or not isinstance(reference["intent_sha256"], str) or _SHA.fullmatch(reference["intent_sha256"]) is None
            or outcome not in {"started", "cancelled", "failed"}
            or (outcome == "failed" and pid is not None)
            or (outcome == "started" and (type(pid) is not int or pid <= 1))
            or (outcome == "cancelled" and pid is not None and (type(pid) is not int or pid <= 1))
            or (outcome == "failed" and not isinstance(recovery, dict))
            or (outcome != "failed" and recovery is not None)):
        raise ValueError("Invalid controller launch confirmation")
    with workflow.state.open_directory(Path(path)) as directory:
        name = "intent-" + str(reference["number"]) + ".json"
        guard(name)
        _, digest = journal.read_at(directory, name)
        if digest != reference["intent_sha256"]:
            raise ValueError("Controller launch intent changed")
        result = {"schema_version": 1, "number": reference["number"], "intent_sha256": digest, "pid": pid,
                  "outcome": outcome}
        if recovery is not None:
            result["recovery"] = recovery
        journal.publish_at(directory, "result-" + str(reference["number"]) + ".json", result,
                           guard=guard, before_link=verify)
        verify()
