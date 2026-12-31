"""Bind a host-executable probe to exhausted, unstarted author attempts."""

import importlib.util
import os
from pathlib import Path
import re
import sys


CHECK_ID = "author.host-executable"
UNAVAILABLE = 7
SCRIPT = '''import importlib.util,sys
from pathlib import Path
source=Path(sys.argv[1])
spec=importlib.util.spec_from_file_location("ship_author_host_probe_workflow",source)
workflow=importlib.util.module_from_spec(spec); spec.loader.exec_module(workflow)
value=workflow.contract(sys.argv[2])
module=workflow._load_internal("author_host_diagnostic")
condition=module.executable_condition(Path(sys.argv[3]),workflow=workflow,value=value)
sys.exit(0 if condition == "available" else 7 if condition in {"missing","not-executable","not-a-regular-file"} else 8)
'''


def load(name):
    spec = importlib.util.spec_from_file_location("ship_author_recovery_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def declaration(contract, value, repo, state_path, phase_id, check_id, *, workflow, journal, runtime, live=True,
                probe_argv=None, counters=None):
    """Derive the exact probe from the frozen original author task and retry chain."""
    contract, state_path = Path(contract), Path(state_path)
    state_hash = workflow.guarded_sha(state_path, value)
    base = "auto-implement-" + state_hash
    match = re.fullmatch(re.escape(base) + r"(?:-retry-([1-9][0-9]*))?", phase_id)
    limit = (value.get("autonomy") or {}).get("technical_retries", 0)
    scope_limit = (value.get("autonomy") or {}).get("scope_reconciliation_retries", 0)
    recovery_limit = (value.get("autonomy") or {}).get("recovery_retries", 0)
    attempt = int(match.group(1) or 0) if match else -1
    workflow.require(repo in value.get("repos", []) and check_id == CHECK_ID and match is not None
                     and all(type(item) is int and item >= 0 for item in (limit, scope_limit, recovery_limit))
                     and attempt <= limit + scope_limit + recovery_limit and state_path.parent == contract.parent / repo,
                     "Host recovery does not bind an exhausted initial-author attempt")
    previous = workflow.guarded_load(state_path, value)
    workflow.require(previous.get("status") == "ready", "Host recovery requires the original ready state")
    library = Path(__file__).parent
    dependencies = ("agent_operation", "module_loader", "agent_command", "agent_result", "operation_journal",
                    "runtime_access", "descriptor_paths", "repository_locks", "process_guard", "git_index",
                    "artifact_validation", "state_operations", "baseline", "touched_scope", "git_capture",
                    "author_preintent_retry", "preintent_retirement", "agent_implementation_retry",
                    "agent_implementation_result")
    paths = [*(library / (name + ".py") for name in dependencies), library.parent / "scripts" / "ship_state.py"]
    runtime.guard(contract, paths)
    for path in paths:
        workflow.guard_path(path, value)
    agent = load("agent_operation")
    # Historical callers may supply a stricter read policy than the contract.
    # All task and journal reads must use that caller's guarded adapters.
    agent.runtime_access = runtime
    agent.operation_journal = journal
    retired = load("author_preintent_retry")
    operations = contract.parent / "operations"
    paths = []
    retry = load("agent_implementation_retry")
    technical_used = scope_used = 0
    for number in range(attempt):
        identifier = base if number == 0 else base + "-retry-" + str(number)
        prior_marker, *_ = retired.paths(contract, identifier)
        if workflow.guarded_exists(prior_marker, value):
            paths.extend(retired.validate(contract, value, repo, identifier, state_path, workflow=workflow,
                                          journal=journal, agent=agent, live=False))
            technical_used = min(technical_used + 1, limit)
            continue
        start = contract.parent / "telemetry" / (identifier + "-start.json")
        end = contract.parent / "telemetry" / (identifier + "-end.json")
        decision_path = contract.parent / repo / "author" / identifier / "retry-decision.json"
        runtime.guard(contract, [start, end, decision_path])
        boundary, end_sha = journal.read(end)
        decision, _ = journal.read(decision_path)
        workflow.require(isinstance(boundary, dict) and boundary.get("phase_id") == identifier
                         and boundary.get("event") == "phase-end" and boundary.get("status") in {"failed", "blocked", "interrupted"}
                         and boundary.get("start_sha256") == workflow.guarded_sha(start, value)
                         and isinstance(decision, dict) and decision.get("phase_id") == identifier
                         and decision.get("state_path") == str(state_path) and decision.get("state_sha256") == state_hash
                         and decision.get("phase_end_sha256") == end_sha,
                         "Prior author retry does not bind its completed phase")
        observed = agent.inspect(operations, identifier, recorded_end=boundary,
                                 read_policy=lambda _: workflow.read_policy(value))
        evidence = contract.parent / repo / "author" / identifier / "evidence"
        failure = retry.failure_for_decision(observed, evidence, decision)
        if (failure is None and boundary.get("status") == "blocked" and retry.completed_handoff(observed)
                and decision.get("reconciliation") is not None):
            failure = "scope-reconciliation"
        workflow.require(failure is not None and decision.get("failure") == failure,
                         "Prior author retry category differs from observed failure")
        if failure == "scope-reconciliation":
            scope_used += 1
        else:
            technical_used += 1
        hashes = boundary.get("agent_operation_artifact_hashes")
        workflow.require(isinstance(hashes, dict) and hashes, "Prior author phase lacks operation evidence")
        for path, digest in hashes.items():
            runtime.guard(contract, [Path(path)])
            workflow.require(workflow.guarded_sha(path, value) == digest, "Prior author operation evidence changed")
        paths.extend([str(start), str(end), str(decision_path), *hashes])
    workflow.require(technical_used == limit and scope_used <= scope_limit,
                     "Host recovery requires exhausted technical retries within the scope budget")
    if counters is not None:
        counters.update(technical_retries_used=technical_used, scope_reconciliation_retries_used=scope_used)
    paths.extend(retired.validate(contract, value, repo, phase_id, state_path, workflow=workflow,
                                  journal=journal, agent=agent, live=live))
    task = agent.load_task(operations, phase_id, check_live_role=False)
    marker, _, task_path, *_ = retired.paths(contract, phase_id)
    decision = workflow.guarded_load(marker, value)
    saved_task, digest = journal.read(task_path)
    workflow.require(saved_task == task and digest == decision.get("task_sha256"), "Retired author task changed")
    executable = Path(task["argv"][0])
    runtime.guard(contract, [executable, Path(workflow.__file__)])
    if live:
        agent.verify_repair_source(task, inherited_value=value)
    runtime.guard(contract, [Path("/tmp"), Path("/tmp") / ("ship-workflow-locks-" + str(os.getuid()))])
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    runtime.guard(contract, [Path(item["path"]) for item in locks])
    suffix = ["-I", "-B", "-c", SCRIPT, str(workflow.guarded_resolve(Path(workflow.__file__).absolute(), value)),
              str(contract), str(executable)]
    if probe_argv is None:
        argv = [sys.executable, *suffix]
    else:
        workflow.require(isinstance(probe_argv, list) and len(probe_argv) == len(suffix) + 1
                         and isinstance(probe_argv[0], str) and Path(probe_argv[0]).is_absolute()
                         and probe_argv[1:] == suffix, "Recorded host probe command changed")
        argv = probe_argv
    runtime.guard(contract, [Path(argv[0])])
    return {"argv": argv, "unavailable_exit_code": UNAVAILABLE}, locks, marker, paths


def preflight(contract, value, task, *, workflow, journal, runtime):
    declared, locks, failure, paths = declaration(contract, value, task["repo"], Path(task["state_path"]),
        task["phase_id"], task["check_id"], workflow=workflow, journal=journal, runtime=runtime, probe_argv=task["argv"])
    workflow.require(task["argv"] == declared["argv"] and task["locks"] == locks
                     and task["failure_path"] == str(failure) and task["cwd"] == value["repo_paths"][task["repo"]],
                     "Host recovery probe differs from its retired author task")
    return [Path(path) for path in paths]
