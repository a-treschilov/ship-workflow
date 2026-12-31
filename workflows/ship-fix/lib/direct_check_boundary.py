"""Bind direct-check boundaries to a confirmed enclosing check operation when possible."""

from pathlib import Path
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import os
import re
import secrets


class Boundary:
    def __init__(self):
        self.unconfirmed = False


@contextmanager
def track(contract_path, repo, out_dir, group, *, workflow):
    """Record execution before releasing the run lock; leave uncertain exits open."""
    value = workflow.contract(str(contract_path))
    workflow.require(repo in value["repos"], "Unknown check repository")
    identifier = "direct-check-" + secrets.token_hex(16)
    operations = workflow.guarded_resolve(Path(contract_path).absolute(), value).parent / "operations"
    start, end = operations / (identifier + "-start.json"), operations / (identifier + "-end.json")
    workflow.guard_path(start, value)
    workflow.guard_path(end, value)
    journal = workflow._load_internal("operation_journal")
    with workflow.prepare_run_artifact(str(contract_path), repo), workflow.failed_check_boundary(contract_path):
        workflow.require(workflow.contract(str(contract_path)) == value, "Contract changed before direct check")
        workflow.require(not workflow.pending_slice_failed_check(str(contract_path), repo),
                         "A failed-check repair reserves this repository")
        with workflow.state.open_directory(operations, create=True):
            pass
        marker = {"schema_version": 1, "id": identifier, "run_id": value["run_id"], "repo": repo,
                  "group": group, "out_dir": str(Path(out_dir).absolute()),
                  "at": datetime.now(timezone.utc).isoformat()}
        binding = (author_origin(contract_path, value, repo, workflow=workflow) if group == "task-run"
                   else origin(contract_path, value, repo, out_dir, workflow=workflow))
        if binding is not None:
            marker["origin"] = binding
        journal.publish(start, marker, policy_contract=str(contract_path))
    boundary = Boundary()
    try:
        yield boundary
    except (Exception, SystemExit):
        if boundary.unconfirmed:
            raise
        with workflow.failed_check_boundary(contract_path):
            journal.publish(end, {"schema_version": 1, "id": identifier, "start_sha256": workflow.guarded_sha(start, value),
                                  "status": "returned-error", "at": datetime.now(timezone.utc).isoformat()},
                            policy_contract=str(contract_path))
        raise
    if boundary.unconfirmed:
        return
    with workflow.failed_check_boundary(contract_path):
        journal.publish(end, {"schema_version": 1, "id": identifier, "start_sha256": workflow.guarded_sha(start, value),
                              "status": "returned", "at": datetime.now(timezone.utc).isoformat()},
                        policy_contract=str(contract_path))


def origin(contract_path, value, repo, out_dir, *, workflow):
    contract = Path(contract_path)
    identifier = Path(out_dir).name
    if not re.fullmatch(r"auto-(?:preflight|pre-review|gates|slice-pre-review)-[A-Za-z0-9_-]+", identifier):
        return None
    operations = contract.parent / "operations"
    task_path = operations / (identifier + "-gate-task.json")
    intent_path = operations / (identifier + "-intent.json")
    process_path = operations / (identifier + "-process.json")
    process_end = operations / (identifier + "-process-end.json")
    for path in (task_path, intent_path, process_path, process_end):
        workflow.guard_path(path, value)
    if (workflow.guarded_exists(process_end, value)
            or not all(workflow.guarded_exists(path, value) for path in (task_path, intent_path, process_path))):
        return None
    task = workflow.guarded_load(task_path, value)
    intent = workflow.guarded_load(intent_path, value)
    process = workflow.guarded_load(process_path, value)
    argv = task.get("argv") if isinstance(task, dict) else None
    def argument(flag, expected):
        return isinstance(argv, list) and argv.count(flag) == 1 and argv.index(flag) + 1 < len(argv) and argv[argv.index(flag) + 1] == expected
    if not (isinstance(task, dict) and task.get("id") == identifier and task.get("contract_path") == str(contract)
            and argument("--contract", str(contract)) and argument("--repo", repo)
            and argument("--out-dir", str(Path(out_dir))) and isinstance(intent, dict)
            and intent.get("argv") == argv and intent.get("cwd") == task.get("cwd")
            and intent.get("locks") == task.get("locks") and intent.get("policy_contract") == str(contract)
            and isinstance(process, dict) and process.get("id") == identifier
            and process.get("group") == os.getpgrp() and process.get("intent_sha256") == workflow.guarded_sha(intent_path, value)):
        return None
    return {"operation_id": identifier, "process_path": str(process_path),
            "process_sha256": workflow.guarded_sha(process_path, value)}


def author_binding(contract_path, value, repo, identifier, *, workflow):
    """Validate the author task, its phase and the operation actually holding its process group."""
    contract = Path(contract_path)
    operations = contract.parent / "operations"
    agent = workflow._load_internal("agent_operation")
    task = agent.load_task(operations, identifier, check_live_role=False)
    phase = workflow.guarded_load(task["phase_start_path"], value)
    intent_path = operations / (identifier + "-intent.json")
    process_path = operations / (identifier + "-process.json")
    for path in (intent_path, process_path):
        workflow.guard_path(path, value)
    intent = workflow.guarded_load(intent_path, value)
    process = workflow.guarded_load(process_path, value)
    workflow.require(task.get("role") == "implementer" and task.get("contract_path") == str(contract)
                     and phase.get("repo") == repo and intent.get("id") == identifier
                     and intent.get("policy_contract") == str(contract) and intent.get("argv") == task.get("argv")
                     and intent.get("cwd") == task.get("cwd") and intent.get("locks") == task.get("locks")
                     and intent.get("stdin_sha256") == hashlib.sha256(task["prompt"].encode()).hexdigest()
                     and process.get("id") == identifier
                     and process.get("intent_sha256") == workflow.guarded_sha(intent_path, value),
                     "Direct check author operation is not bound to its task")
    return task, process


def author_origin(contract_path, value, repo, *, workflow):
    operations = Path(contract_path).parent / "operations"
    matches = []
    for name in workflow.guarded_names(operations, value):
        if not name.endswith("-process.json"):
            continue
        identifier = name[:-len("-process.json")]
        try:
            task, process = author_binding(contract_path, value, repo, identifier, workflow=workflow)
            end = operations / (identifier + "-process-end.json")
            workflow.guard_path(end, value)
            if process.get("group") != os.getpgrp() or workflow.guarded_exists(end, value):
                continue
            process_path = operations / name
            task_path = operations / (identifier + "-task.json")
            matches.append({"kind": "author", "operation_id": identifier, "process_path": str(process_path),
                            "process_sha256": workflow.guarded_sha(process_path, value),
                            "task_sha256": workflow.guarded_sha(task_path, value)})
        except (ValueError, OSError, KeyError, TypeError):
            continue
    workflow.require(len(matches) <= 1, "Direct check matches multiple author process groups")
    return matches[0] if matches else None


def confirmed_exit(contract_path, value, repo, start, *, workflow, journal):
    """Only a bound guardian process-end can settle an interrupted direct boundary."""
    binding = start.get("origin")
    if isinstance(binding, dict) and binding.get("kind") == "author":
        return confirmed_author_exit(contract_path, value, repo, binding, workflow=workflow, journal=journal)
    if not isinstance(binding, dict) or set(binding) != {"operation_id", "process_path", "process_sha256"}:
        return False
    identifier = binding.get("operation_id")
    if not isinstance(identifier, str) or not re.fullmatch(r"auto-(?:preflight|pre-review|gates|slice-pre-review)-[A-Za-z0-9_-]+", identifier):
        return False
    contract = Path(contract_path)
    operations = contract.parent / "operations"
    process_path, task_path = operations / (identifier + "-process.json"), operations / (identifier + "-gate-task.json")
    intent_path, end_path = operations / (identifier + "-intent.json"), operations / (identifier + "-process-end.json")
    for path in (process_path, task_path, intent_path, end_path):
        workflow.guard_path(path, value)
    if binding["process_path"] != str(process_path) or not all(workflow.guarded_exists(path, value)
                                                                 for path in (process_path, task_path, intent_path, end_path)):
        return False
    process = workflow.guarded_load(process_path, value)
    task = workflow.guarded_load(task_path, value)
    intent = workflow.guarded_load(intent_path, value)
    end = workflow.guarded_load(end_path, value)
    argv = task.get("argv") if isinstance(task, dict) else None
    def argument(flag, expected):
        return isinstance(argv, list) and argv.count(flag) == 1 and argv.index(flag) + 1 < len(argv) and argv[argv.index(flag) + 1] == expected
    if not (workflow.guarded_sha(process_path, value) == binding["process_sha256"] and isinstance(process, dict)
            and process.get("id") == identifier and process.get("intent_sha256") == workflow.guarded_sha(intent_path, value)
            and isinstance(end, dict) and end.get("id") == identifier and end.get("group") == process.get("group")
            and end.get("start_sha256") == binding["process_sha256"] and isinstance(task, dict) and task.get("id") == identifier
            and task.get("contract_path") == str(contract) and argument("--contract", str(contract))
            and argument("--repo", repo) and argument("--out-dir", start.get("out_dir"))
            and isinstance(intent, dict) and intent.get("argv") == argv and intent.get("cwd") == task.get("cwd")
            and intent.get("locks") == task.get("locks") and intent.get("policy_contract") == str(contract)):
        return False
    observed = journal.inspect(operations, identifier)
    return (observed.get("status") == "finished" or
            (observed.get("status") == "uncertain" and observed.get("process", {}).get("status") == "exited"))


def confirmed_author_exit(contract_path, value, repo, binding, *, workflow, journal):
    if set(binding) != {"kind", "operation_id", "process_path", "process_sha256", "task_sha256"}:
        return False
    identifier = binding.get("operation_id")
    if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
        return False
    operations = Path(contract_path).parent / "operations"
    process_path, task_path = operations / (identifier + "-process.json"), operations / (identifier + "-task.json")
    end_path = operations / (identifier + "-process-end.json")
    try:
        workflow.guard_path(end_path, value)
        if (binding["process_path"] != str(process_path) or not workflow.guarded_exists(end_path, value)
                or workflow.guarded_sha(process_path, value) != binding["process_sha256"]
                or workflow.guarded_sha(task_path, value) != binding["task_sha256"]):
            return False
        _, process = author_binding(contract_path, value, repo, identifier, workflow=workflow)
        end = workflow.guarded_load(end_path, value)
        if not (end.get("id") == identifier and end.get("group") == process.get("group")
                and end.get("start_sha256") == binding["process_sha256"]):
            return False
        observed = journal.inspect(operations, identifier)
        return (observed.get("status") == "finished" or
                (observed.get("status") == "uncertain" and observed.get("process", {}).get("status") == "exited"))
    except (ValueError, OSError, KeyError, TypeError):
        return False
