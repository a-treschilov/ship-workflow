"""Bind direct-check boundaries to a confirmed enclosing check operation when possible."""

from pathlib import Path
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import hashlib
import os
import re
import secrets


class Boundary:
    def __init__(self, *, bound=False, command_sha256=None):
        self.unconfirmed = True
        self.bound = bound
        self.command_sha256 = command_sha256


def policy_scope(contract, value, *, workflow):
    """Carry restrictions without changing the selected controller binding."""
    policies = workflow.read_policy(value)
    if not policies:
        return nullcontext()
    return workflow.state.controller_binding.read_scope(contract, policies)


def effective_value(contract, value, *, workflow):
    policies, expected = workflow.state.controller_binding.merge(
        contract, workflow.read_policy(value), value.get("_expected_contract_sha256"))
    if policies:
        value = workflow.with_read_policy(value, policies)
    if expected is not None:
        value = {**value, "_expected_contract_sha256": expected}
    return value


@contextmanager
def track(contract_path, repo, out_dir, group, *, workflow, slice_id=None, author_phase_id=None, author_task_path=None,
          command_sha256=None):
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
        binding = (author_origin(contract_path, value, repo, workflow=workflow) if group == "task-run"
                   else origin(contract_path, value, repo, out_dir, workflow=workflow))
        reserved = workflow.pending_slice_failed_check(str(contract_path), repo)
        if reserved:
            if group == "task-run":
                workflow.require(reserved_author_check(contract_path, value, repo, out_dir, slice_id, author_phase_id,
                                                       author_task_path, binding, reserved, workflow=workflow),
                                 "A failed-check repair reserves this repository")
            else:
                workflow.require(reserved_slice_check(contract_path, value, repo, group, slice_id, binding, reserved,
                                                      workflow=workflow), "A failed-check repair reserves this repository")
                require_unique_reserved_check(operations, value, binding, workflow=workflow)
            require_settled_reserved_checks(contract_path, operations, value, repo, workflow=workflow, journal=journal,
                                            current_binding=binding, current_command_sha256=command_sha256)
        with workflow.state.open_directory(operations, create=True):
            pass
        marker = {"schema_version": 1, "id": identifier, "run_id": value["run_id"], "repo": repo,
                  "group": group, "out_dir": str(Path(out_dir).absolute()),
                  "at": datetime.now(timezone.utc).isoformat()}
        if binding is not None:
            marker["origin"] = binding
        if command_sha256 is not None:
            workflow.require(isinstance(command_sha256, str) and re.fullmatch(r"[0-9a-f]{64}", command_sha256),
                             "Invalid direct-check command identity")
            marker["command_sha256"] = command_sha256
        journal.publish(start, marker, policy_contract=str(contract_path))
    boundary = Boundary(bound=binding is not None, command_sha256=command_sha256)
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


def reserved_author_check(contract_path, value, repo, out_dir, slice_id, author_phase_id, author_task_path, binding,
                          reserved, *, workflow):
    """Allow the bound original author to run checks for its assigned task."""
    if (not isinstance(binding, dict) or binding.get("kind") != "author"
            or binding.get("operation_id") != author_phase_id
            or slice_id not in reserved["authorization"].get("execution_order", [])):
        return False
    task_path = Path(contract_path).parent / "tasks" / (author_phase_id + ".json")
    if author_task_path != str(task_path):
        return False
    task = workflow.guarded_load(task_path, value)
    if not isinstance(task, dict) or task.get("evidence_dir") != str(Path(out_dir)):
        return False
    if task.get("slice_failed_check") is True:
        active = workflow._load_internal("slice_failed_check_phase").validate_active(contract_path, task_path, workflow=workflow)
        checkpoint = active["checkpoint"]
        return (checkpoint.get("repo") == repo and checkpoint.get("slice_id") == slice_id
                and checkpoint.get("reservation_path") == reserved["path"]
                and checkpoint.get("reservation_sha256") == reserved["sha256"])
    return (reserved_review_task(contract_path, value, repo, slice_id, author_phase_id, task_path, reserved, workflow=workflow)
            or reserved_gate_task(contract_path, value, repo, slice_id, author_phase_id, task_path, reserved, workflow=workflow))


def reserved_review_task(contract_path, value, repo, slice_id, identifier, task_path, reserved, *, workflow):
    """Authenticate a review-fix assignment made during the same repair."""
    if slice_id not in reserved["authorization"].get("execution_order", []):
        return False
    contract = Path(contract_path)
    start = workflow.guarded_load(contract.parent / "telemetry" / (identifier + "-start.json"), value)
    observation = start.get("slice_repair_source") if isinstance(start, dict) else None
    if (not isinstance(observation, dict) or start.get("phase") != "review-fix" or start.get("action") != "review-fix"
            or start.get("slice_id") != slice_id or start.get("repo") != repo
            or observation.get("integration_context", {}).get("reservation") !=
            {"path": reserved["path"], "sha256": reserved["sha256"]}):
        return False
    rows = workflow.history(contract.parent / repo / "slices" / slice_id, value)
    if (not rows or rows[-1][2].get("status") != "needs-fix" or str(rows[-1][1]) != start.get("previous_state_path")
            or not isinstance(start.get("agent_id"), str) or not start["agent_id"]
            or start.get("agent_id") != rows[-1][2].get("author_agent_id")):
        return False
    partial, recovery = None, None
    if re.search(r"-retry-[1-9][0-9]*$", identifier):
        retry = workflow._load_internal("slice_repair_retry")
        base = retry.base_identifier(rows[-1][1], value, workflow=workflow)
        match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", identifier)
        if match is None:
            return False
        _, _, partial, recovery = retry.validate_chain(contract, value, repo, slice_id, rows[-1][1], rows[-1][2],
                                                         int(match.group(1)), start["at"], workflow=workflow)
    if start.get("repair_recovery_path") != recovery:
        return False
    workflow._load_internal("slice_author_binding").verify_historical(contract, value, repo, slice_id, observation,
                                                                      start["at"], workflow=workflow, partial_source=partial)
    original = workflow.guarded_load(rows[0][2]["implementation_task_path"], value)
    directory = contract.parent / repo / "slices" / slice_id / "repair" / identifier
    expected = {**original, "slice_author_phase_id": identifier, "evidence_dir": str(directory / "evidence"),
                "findings": rows[-1][2]["review_path"], "round_dir": str(directory / "round")}
    return task_path == contract.parent / "tasks" / (identifier + ".json") and workflow.guarded_load(task_path, value) == expected


def reserved_gate_task(contract_path, value, repo, slice_id, identifier, task_path, reserved, *, workflow):
    """Authenticate a gate-fix assignment against the current failed-check reservation."""
    if slice_id not in reserved["authorization"].get("execution_order", []):
        return False
    contract = Path(contract_path)
    start = workflow.guarded_load(contract.parent / "telemetry" / (identifier + "-start.json"), value)
    observation = start.get("slice_repair_source") if isinstance(start, dict) else None
    if (not isinstance(start, dict) or start.get("phase") != "gate-fix" or start.get("action") != "gate-fix"
            or start.get("slice_id") != slice_id or start.get("repo") != repo or not isinstance(observation, dict)):
        return False
    workflow.validate_history(str(contract), repo)
    repo_rows = workflow.history(contract.parent / repo, value)
    current = repo_rows[-1] if repo_rows else None
    gate = current[2].get("slice_gate_reservation") if current else None
    if (not current or str(current[1]) != start.get("gate_reservation_state_path")
            or workflow.guarded_sha(current[1], value) != start.get("gate_reservation_state_sha256")
            or not isinstance(gate, dict) or gate.get("slice_id") != slice_id
            or gate.get("slice_state_path") != start.get("previous_state_path")
            or gate.get("slice_state_sha256") != start.get("previous_state_sha256")
            or observation.get("gate_failure") != {"path": gate.get("path"), "sha256": gate.get("sha256")}
            or current[2].get("slice_failed_check_reservation") != reserved["reference"]):
        return False
    rows = workflow.history(contract.parent / repo / "slices" / slice_id, value)
    if (not rows or str(rows[-1][1]) != start.get("previous_state_path")
            or workflow.guarded_sha(rows[-1][1], value) != start.get("previous_state_sha256")
            or not isinstance(start.get("agent_id"), str) or not start["agent_id"]
            or start.get("agent_id") != rows[-1][2].get("author_agent_id")):
        return False
    base = "auto-slice-gate-fix-" + start["gate_reservation_state_sha256"]
    match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", identifier)
    if start.get("phase_id") != identifier or (identifier != base and match is None):
        return False
    partial, recovery, allowed = None, None, ()
    if match:
        _, _, partial, recovery, allowed, _, _ = workflow._load_internal("slice_gate_retry").validate_chain(
            contract, value, repo, slice_id, rows[-1][1], rows[-1][2], current[1], int(match.group(1)),
            start["at"], workflow=workflow)
    if start.get("repair_recovery_path") != recovery:
        return False
    workflow._load_internal("slice_author_binding").verify_historical(contract, value, repo, slice_id, observation,
        start["at"], workflow=workflow, partial_source=partial, allowed_touched=allowed)
    original = workflow.guarded_load(rows[0][2]["implementation_task_path"], value)
    directory = contract.parent / repo / "slices" / slice_id / "gate-repair" / identifier
    expected = {**original, "slice_author_phase_id": identifier, "evidence_dir": str(directory / "evidence")}
    return task_path == contract.parent / "tasks" / (identifier + ".json") and workflow.guarded_load(task_path, value) == expected


def require_unique_reserved_check(operations, value, binding, *, workflow):
    """One guarded operation can claim only one direct-check boundary."""
    if not workflow.guarded_exists(operations, value):
        return
    for name in workflow.guarded_names(operations, value):
        if not name.startswith("direct-check-") or not name.endswith("-start.json"):
            continue
        record = workflow.guarded_load(operations / name, value)
        workflow.require(isinstance(record, dict), "Invalid direct-check boundary")
        previous = record.get("origin")
        workflow.require(not isinstance(previous, dict) or previous.get("operation_id") != binding["operation_id"],
                         "This guarded operation has already started a direct check")


def require_settled_reserved_checks(contract_path, operations, value, repo, *, workflow, journal, current_binding=None,
                                    current_command_sha256=None):
    """Accept only a recorded check end or its bound guardian group's exit."""
    if not workflow.guarded_exists(operations, value):
        return
    for name in workflow.guarded_names(operations, value):
        if not name.startswith("direct-check-") or not name.endswith("-start.json"):
            continue
        path = operations / name
        start = workflow.guarded_load(path, value)
        workflow.require(isinstance(start, dict), "Invalid direct-check boundary")
        if start.get("repo") != repo:
            continue
        identifier = start.get("id")
        workflow.require(isinstance(identifier, str) and name == identifier + "-start.json"
                         and start.get("schema_version") == 1 and start.get("run_id") == value["run_id"],
                         "Invalid author check boundary")
        end_path = operations / (identifier + "-end.json")
        if not workflow.guarded_exists(end_path, value) and confirmed_exit(
                contract_path, value, repo, start, workflow=workflow, journal=journal):
            continue
        workflow.require(workflow.guarded_exists(end_path, value), "Previous repository check requires reconciliation")
        end = workflow.guarded_load(end_path, value)
        workflow.require(isinstance(end, dict) and end.get("schema_version") == 1 and end.get("id") == identifier
                         and end.get("start_sha256") == workflow.guarded_sha(path, value)
                         and end.get("status") in {"returned", "returned-error"},
                         "Previous author check has no valid completion boundary")
        prior = start.get("origin")
        same_author = (isinstance(prior, dict) and prior.get("kind") == "author" and prior == current_binding
                       and isinstance(current_command_sha256, str)
                       and isinstance(start.get("command_sha256"), str)
                       and start["command_sha256"] != current_command_sha256)
        if not same_author:
            workflow.require(confirmed_exit(contract_path, value, repo, start, workflow=workflow, journal=journal),
                             "Previous repository check requires reconciliation")


def reserved_slice_check(contract_path, value, repo, group, slice_id, binding, reserved, *, workflow):
    """Allow only the guarded slice check belonging to the current repair."""
    if group != "pre_review_checks" or not isinstance(binding, dict):
        return False
    identifier = binding.get("operation_id")
    if not isinstance(identifier, str) or not re.fullmatch(r"auto-slice-pre-review-[A-Za-z0-9_-]+", identifier):
        return False
    contract = Path(contract_path)
    task_path = contract.parent / "operations" / (identifier + "-gate-task.json")
    task = workflow.guarded_load(task_path, value)
    if not isinstance(task, dict) or task.get("slice_id") != slice_id or slice_id not in reserved["authorization"].get("execution_order", []):
        return False
    argv = task.get("argv")
    if (not isinstance(argv, list) or argv.count("--slice") != 1 or argv.count("--group") != 1
            or argv.index("--slice") + 1 >= len(argv) or argv[argv.index("--slice") + 1] != slice_id
            or argv.index("--group") + 1 >= len(argv) or argv[argv.index("--group") + 1] != group):
        return False
    rows = workflow.history(contract.parent / repo / "slices" / slice_id, value)
    if not rows or task.get("repo") != repo or task.get("state_path") != str(rows[-1][1]):
        return False
    if task.get("state_sha256") != workflow.guarded_sha(rows[-1][1], value):
        return False
    checkpoint_path = task.get("integration_path") or rows[-1][2].get("integration_path")
    if not isinstance(checkpoint_path, str):
        return False
    checkpoint = workflow._load_internal("slice_failed_check_checkpoint").verify_historical(
        contract, repo, slice_id, checkpoint_path, workflow.guarded_sha(checkpoint_path, value), workflow=workflow)
    return (checkpoint.get("reservation_path") == reserved["path"]
            and checkpoint.get("reservation_sha256") == reserved["sha256"]
            and checkpoint.get("authorization_path") == reserved["reference"]["path"]
            and checkpoint.get("authorization_sha256") == reserved["reference"]["sha256"])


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
    value = effective_value(contract, value, workflow=workflow)
    operations = contract.parent / "operations"
    workflow.guard_path(Path(__file__).with_name("agent_operation.py"), value)
    agent = workflow._load_internal("agent_operation")
    with policy_scope(contract, value, workflow=workflow):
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
                     and process.get("schema_version") == 1 and process.get("id") == identifier
                     and type(process.get("group")) is int and process["group"] > 0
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
    value = effective_value(contract_path, value, workflow=workflow)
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
            and process.get("schema_version") == 1 and process.get("id") == identifier
            and type(process.get("group")) is int and process["group"] > 0
            and process.get("intent_sha256") == workflow.guarded_sha(intent_path, value)
            and isinstance(end, dict) and end.get("schema_version") == 1
            and end.get("id") == identifier and end.get("group") == process.get("group")
            and end.get("start_sha256") == binding["process_sha256"] and isinstance(task, dict) and task.get("id") == identifier
            and task.get("contract_path") == str(contract) and argument("--contract", str(contract))
            and argument("--repo", repo) and argument("--out-dir", start.get("out_dir"))
            and isinstance(intent, dict) and intent.get("argv") == argv and intent.get("cwd") == task.get("cwd")
            and intent.get("locks") == task.get("locks") and intent.get("policy_contract") == str(contract)):
        return False
    workflow.guard_path(operations, value)
    observed = journal.inspect(operations, identifier, guard=lambda name: workflow.guard_path(operations / name, value))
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
        if not (isinstance(end, dict) and end.get("schema_version") == 1
                and end.get("id") == identifier and end.get("group") == process.get("group")
                and end.get("start_sha256") == binding["process_sha256"]):
            return False
        workflow.guard_path(operations, value)
        observed = journal.inspect(operations, identifier, guard=lambda name: workflow.guard_path(operations / name, value))
        return (observed.get("status") == "finished" or
                (observed.get("status") == "uncertain" and observed.get("process", {}).get("status") == "exited"))
    except (ValueError, OSError, KeyError, TypeError):
        return False
