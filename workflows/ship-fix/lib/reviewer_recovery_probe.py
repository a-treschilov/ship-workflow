"""Bind a host-executable probe to an exhausted repository reviewer launch."""

import importlib.util
import os
from pathlib import Path
import re
import sys


CHECK_ID = "reviewer.host-executable"


def load(name, *, contract, runtime):
    source = Path(__file__).with_name(name + ".py")
    runtime.guard(contract, [source])
    spec = importlib.util.spec_from_file_location("ship_reviewer_recovery_" + name, source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def declaration(contract, value, repo, state_path, phase_id, check_id, *, workflow, journal, runtime, live=True,
                probe_argv=None):
    contract, state_path = Path(contract), Path(state_path)
    state_hash = workflow.guarded_sha(state_path, value)
    base = "auto-review-" + state_hash
    match = re.fullmatch(re.escape(base) + r"(?:-retry-([1-9][0-9]*))?", phase_id)
    limit = (value.get("autonomy") or {}).get("technical_retries", 0)
    recovery_limit = (value.get("autonomy") or {}).get("recovery_retries", 0)
    attempt = int(match.group(1) or 0) if match else -1
    workflow.require(repo in value.get("repos", []) and check_id == CHECK_ID and match is not None
                     and type(limit) is int and type(recovery_limit) is int and 0 <= limit <= attempt <= limit + recovery_limit
                     and state_path.parent == contract.parent / repo,
                     "Host recovery does not bind an exhausted repository reviewer")
    previous = workflow.guarded_load(state_path, value)
    workflow.require(previous.get("status") == "pre-review-passed", "Reviewer recovery requires its original state")
    library = Path(__file__).parent
    dependencies = ("module_loader", "agent_command", "agent_result", "operation_journal", "runtime_access",
                    "descriptor_paths", "repository_locks", "repo_handoffs", "process_guard", "git_index", "artifact_validation",
                    "state_operations", "baseline", "touched_scope", "git_capture")
    runtime.guard(contract, [*(library / (name + ".py") for name in dependencies),
                             library.parent / "scripts" / "ship_state.py"])
    runtime.guard(contract, [Path("/tmp"), Path("/tmp") / ("ship-workflow-locks-" + str(os.getuid()))])
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    runtime.guard(contract, [Path(item["path"]) for item in locks])
    agent = load("agent_operation", contract=contract, runtime=runtime)
    agent.runtime_access, agent.operation_journal = runtime, journal
    runtime.guard(contract, [Path(__file__).with_name("preintent_retirement.py")])
    retired = load("agent_preintent_retry", contract=contract, runtime=runtime)
    classify = load("agent_review_retry", contract=contract, runtime=runtime).technical_failure
    decode = load("agent_review_response", contract=contract, runtime=runtime).decode
    operations = contract.parent / "operations"
    paths = []
    for number in range(attempt):
        prior = base if number == 0 else base + "-retry-" + str(number)
        marker, *_ = retired.paths(contract, prior)
        if workflow.guarded_exists(marker, value):
            retired.validate(contract, value, repo, prior, state_hash, workflow=workflow, journal=journal, agent=agent, live=live)
            paths.extend(map(str, retired.paths(contract, prior)))
            continue
        workflow.require(number < limit, "A recovered reviewer attempt has no retirement evidence")
        start = contract.parent / "telemetry" / (prior + "-start.json")
        end = contract.parent / "telemetry" / (prior + "-end.json")
        runtime.guard(contract, [start, end])
        boundary, _ = journal.read(end)
        workflow.require(isinstance(boundary, dict) and boundary.get("phase_id") == prior
                         and boundary.get("event") == "phase-end" and boundary.get("phase") == "review"
                         and boundary.get("run_id") == value["run_id"] and boundary.get("workflow") == value["workflow"]
                         and boundary.get("repo") == repo and boundary.get("previous_state_sha256") == state_hash
                         and boundary.get("status") in {"passed", "failed", "blocked", "interrupted"}
                         and boundary.get("start_sha256") == workflow.guarded_sha(start, value),
                         "Prior reviewer attempt does not bind its phase")
        observed = agent.inspect(operations, prior, recorded_end=boundary, read_policy=lambda _: workflow.read_policy(value))
        agent.require_phase_status(observed, boundary["status"])
        workflow.require(classify(observed, boundary, decode=decode) is not None, "Prior reviewer attempt is not a technical failure")
        hashes = boundary.get("agent_operation_artifact_hashes")
        workflow.require(isinstance(hashes, dict) and hashes, "Prior reviewer phase lacks operation evidence")
        for path, digest in hashes.items():
            runtime.guard(contract, [Path(path)])
            workflow.require(workflow.guarded_sha(path, value) == digest, "Prior reviewer operation evidence changed")
        paths.extend([str(start), str(end), *hashes])
    retired.validate(contract, value, repo, phase_id, state_hash, workflow=workflow, journal=journal, agent=agent, live=live)
    paths.extend(map(str, retired.paths(contract, phase_id)))
    task = agent.load_task(operations, phase_id, check_live_role=False)
    marker, _, task_path, *_ = retired.paths(contract, phase_id)
    decision = workflow.guarded_load(marker, value)
    saved_task, digest = journal.read(task_path)
    workflow.require(saved_task == task and digest == decision.get("task_sha256"), "Retired reviewer task changed")
    executable = Path(task["argv"][0])
    runtime.guard(contract, [executable, Path(workflow.__file__)])
    if live:
        agent.verify_repair_source(task, inherited_value=value)
    author_probe = load("author_recovery_probe", contract=contract, runtime=runtime)
    suffix = ["-I", "-B", "-c", author_probe.SCRIPT, str(workflow.guarded_resolve(Path(workflow.__file__).absolute(), value)),
              str(contract), str(executable)]
    if probe_argv is None:
        argv = [sys.executable, *suffix]
    else:
        workflow.require(isinstance(probe_argv, list) and len(probe_argv) == len(suffix) + 1
                         and isinstance(probe_argv[0], str) and Path(probe_argv[0]).is_absolute()
                         and probe_argv[1:] == suffix, "Recorded reviewer host probe command changed")
        argv = probe_argv
    runtime.guard(contract, [Path(argv[0])])
    return {"argv": argv, "unavailable_exit_code": author_probe.UNAVAILABLE}, locks, marker, paths


def preflight(contract, value, task, *, workflow, journal, runtime):
    declared, locks, failure, paths = declaration(contract, value, task["repo"], Path(task["state_path"]),
        task["phase_id"], task["check_id"], workflow=workflow, journal=journal, runtime=runtime, probe_argv=task["argv"])
    workflow.require(task["argv"] == declared["argv"] and task["locks"] == locks
                     and task["failure_path"] == str(failure) and task["cwd"] == value["repo_paths"][task["repo"]],
                     "Host recovery probe differs from its retired reviewer task")
    return [Path(path) for path in paths]
