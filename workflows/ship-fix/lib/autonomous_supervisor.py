"""Detached control loop for the partially implemented autonomous scheduler.

This internal API does not bootstrap contracts or implement every lifecycle
stage. Stopping the controller does not kill a running guarded operation.
"""

from datetime import datetime, timedelta, timezone
from contextlib import ExitStack, contextmanager
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import select
import stat
import subprocess
import sys
import threading
import time
import traceback


def load(name):
    spec = importlib.util.spec_from_file_location("ship_supervisor_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


schedule = load("autonomous_schedule")
journal = schedule.journal
runtime = schedule.runtime
workflow = schedule.workflow


def operation_observation_request(record):
    """Select a recorded operation without authorizing a replacement."""
    if not isinstance(record, dict):
        return None
    previous = record.get("last_result") if record.get("status") in {"stopped", "interrupted"} else record
    if not isinstance(previous, dict):
        return None
    if previous.get("status") not in {"running", "uncertain"}:
        return None
    if (previous.get("unresolved_operations") or previous.get("dependency_observation")
            or previous.get("dispatch_observation") or previous.get("last_result") is not None):
        return None
    stage, identifier = previous.get("stage"), previous.get("phase_id")
    prefixes = {
        "slice-implement": ("slice-implement",), "slice-review": ("slice-review",),
        "slice-review-fix": ("slice-repair",), "slice-pre-review": ("slice-pre-review", "slice-gate-fix"),
        "slice-check-repair": ("slice-failed-check", "slice-gate-fix", "slice-pre-review", "slice-review", "slice-repair"),
        "preflight": ("preflight",), "pre-review": ("pre-review", "gate-repair"),
        "gates": ("gates", "gate-repair"), "assessment": ("checker", "plan-gap"),
        "review-fix": ("repair",),
        "static-preflight": ("static-preflight",), "static-pre-review": ("static-pre-review",),
        "static-gates": ("static-gates",), "slice-static-pre-review": ("static-pre-review",),
        "slice-static-dependency-recheck": ("static-pre-review",),
        "scenario-before": ("scenario",), "scenario-after": ("scenario",),
    }
    kinds = prefixes.get(stage, ())
    if (not isinstance(identifier, str) or not any(re.fullmatch(
            r"auto-" + re.escape(kind) + r"-[0-9a-f]{64}(?:-retry-[1-9][0-9]*)?", identifier)
            for kind in kinds)
            or not isinstance(previous.get("repo"), str) or not previous["repo"]
            or (stage.startswith("slice-") and (not isinstance(previous.get("slice_id"), str) or not previous["slice_id"]))
            or (not stage.startswith("slice-") and previous.get("slice_id") is not None)
            or previous.get("deadline_at") is None or deadline_elapsed(previous["deadline_at"])):
        return None
    observation = previous.get("observation")
    if isinstance(observation, dict) and observation.get("operation") not in (None, identifier):
        return None
    return previous


def observe_recorded_operation(contract, value, request):
    """Observe the saved worker and its exact task; never dispatch from here."""
    contract = Path(contract)
    identifier, repo, slice_id = request["phase_id"], request["repo"], request.get("slice_id")
    workflow.require(repo in value["repos"], "Operation observation names an unknown repository")
    if slice_id is not None:
        workflow.state.relative_path(slice_id)
        workflow.require(repo in value.get("slice_schedules", {}), "Slice observation names an unknown repository")
        workflow.selected_slice(value, repo, slice_id, value["slice_schedules"][repo]["path"])
    operations = contract.parent / "operations"
    scenario = identifier.startswith("auto-scenario-")
    gate = identifier.startswith(("auto-slice-pre-review-", "auto-preflight-", "auto-pre-review-", "auto-gates-"))
    task_path = operations / (identifier + ("-scenario-task.json" if scenario else "-gate-task.json" if gate else "-task.json"))
    runtime.guard(contract, [operations, task_path])
    task, _ = journal.read(task_path)
    workflow.require(isinstance(task, dict) and task.get("id") == identifier
                     and task.get("contract_path") == str(contract)
                     and task.get("contract_sha256") == workflow.guarded_sha(contract, value),
                     "Operation task differs from the original contract")
    if gate or scenario:
        if gate and slice_id is None:
            state_path = task.get("state_path")
            argv = task.get("argv")
            match = re.fullmatch(r"auto-(?:preflight|pre-review|gates)-([0-9a-f]{64})(?:-retry-[1-9][0-9]*)?", identifier)
            workflow.require(isinstance(state_path, str) and Path(state_path).parent == contract.parent / repo
                             and isinstance(argv, list) and argv.count("--repo") == 1
                             and argv.index("--repo") + 1 < len(argv) and argv[argv.index("--repo") + 1] == repo
                             and argv.count("--contract") == 1 and argv.index("--contract") + 1 < len(argv)
                             and argv[argv.index("--contract") + 1] == str(contract)
                             and match is not None and task.get("state_sha256") == match.group(1),
                             "Check task names another repository state")
            runtime.guard(contract, [Path(state_path)])
            workflow.require(workflow.guarded_sha(state_path, value) == task["state_sha256"],
                             "Check predecessor changed")
        else:
            workflow.require(task.get("repo") == repo and task.get("slice_id") == slice_id,
                             "Check task names another repository or slice")
        if scenario:
            workflow.require(task.get("boundary") == request["stage"].removeprefix("scenario-"),
                             "Scenario task names another boundary")
        observed = journal.inspect_current(operations, identifier)
        intent = observed.get("intent")
        if intent is not None:
            workflow.require(isinstance(intent, dict) and intent.get("schema_version") == 1
                             and intent.get("id") == identifier and intent.get("argv") == task.get("argv")
                             and intent.get("cwd") == task.get("cwd") and intent.get("locks") == task.get("locks")
                             and intent.get("stdin_sha256") is None and intent.get("policy_contract") == str(contract),
                             "Check intent differs from its task")
        terminal = observed.get("status") == "finished"
        process = observed.get("process")
        if observed.get("status") == "uncertain" and isinstance(process, dict) and process.get("status") == "exited":
            for suffix, key in (("-stdout", "stdout_sha256"), ("-stderr", "stderr_sha256")):
                output = operations / (identifier + suffix)
                runtime.guard(contract, [output])
                workflow.require(isinstance(process.get(key), str)
                                 and workflow.guarded_sha(output, value) == process[key],
                                 "Check output changed after process-group exit")
            terminal = True
    else:
        start_path = contract.parent / "telemetry" / (identifier + "-start.json")
        runtime.guard(contract, [start_path])
        start, start_sha = journal.read(start_path)
        phases = {"slice-implement": "implement", "slice-review": "review", "slice-repair": "review-fix",
                  "slice-gate-fix": "gate-fix", "slice-failed-check": "review-fix", "repair": "review-fix",
                  "gate-repair": "gate-fix", "checker": "checker", "plan-gap": "review-fix",
                  "static-preflight": "static-check", "static-pre-review": "static-check", "static-gates": "static-check"}
        kind = next((name for name in phases if identifier.startswith("auto-" + name + "-")), None)
        workflow.require(isinstance(start, dict) and start.get("event") == "phase-start"
                         and start.get("phase_id") == identifier and start.get("repo") == repo
                         and start.get("slice_id") == slice_id and start.get("phase") == phases.get(kind)
                         and task.get("phase_start_path") == str(start_path)
                         and task.get("phase_start_sha256") == start_sha, "Worker phase differs from its task")
        if kind and kind.startswith("static-"):
            workflow.require(start.get("action") == kind.removeprefix("static-"), "Static check names another stage")
        observed = schedule.review.phase.agent_operation.inspect(operations, identifier,
            read_policy=lambda _: workflow.read_policy(value))
        terminal = observed.get("status") in {"result", "recovered-result", "incomplete-result",
                                                "process-failed", "invalid-result"}
    if observed.get("binding_status") == "unverified":
        return {"status": "uncertain", "observation": observed}
    if terminal:
        return {"status": "finished", "observation": observed}
    return {"status": "running" if observed.get("status") == "running" else "uncertain", "observation": observed}


def attribution_observation_request(record):
    """Select only the exact persisted integrated-check attribution operation."""
    if not isinstance(record, dict) or record.get("stage") != "slice-check-attribution":
        return None
    identifier, failed, repo = record.get("phase_id"), record.get("failed_phase_id"), record.get("repo")
    if not isinstance(identifier, str) or not isinstance(failed, str) or not isinstance(repo, str) or not repo:
        return None
    match = re.fullmatch(r"auto-slice-check-attribution-([0-9a-f]{64})-[0-9a-f]{64}", identifier)
    if not match:
        return None
    failed_match = re.fullmatch(r"auto-(pre-review|gates)-" + match.group(1) + r"(?:-retry-[1-9][0-9]*)?", failed)
    if not failed_match:
        return None
    kind = failed_match.group(1)
    if record.get("check_stage") not in (None, kind):
        return None
    return {"repo": repo, "kind": kind, "phase_id": identifier, "failed_phase_id": failed}


def stopped_attribution_observation(record):
    """Select an orderly stopped observer, never an interrupted dispatch."""
    if (not isinstance(record, dict) or record.get("status") != "stopped"
            or record.get("reconciliation_required") is True):
        return None
    previous = record.get("last_result")
    if (not isinstance(previous, dict) or previous.get("status") != "running"
            or previous.get("observation_only") is not True
            or previous.get("reconciliation_required") is True
            or previous.get("unresolved_operations") or previous.get("dependency_observation")
            or previous.get("dispatch_observation") or previous.get("last_result") is not None
            or previous.get("deadline_at") is None or deadline_elapsed(previous["deadline_at"])
            or attribution_observation_request(previous) is None):
        return None
    observation = previous.get("observation")
    if isinstance(observation, dict) and observation.get("operation") not in (None, previous["phase_id"]):
        return None
    return previous


def author_observation_request(record):
    """Select one stopped or interrupted initial-author observation."""
    if not isinstance(record, dict):
        return None
    previous = record.get("last_result") if record.get("status") == "stopped" else record
    if not isinstance(previous, dict):
        return None
    marker = (previous.get("status") == "uncertain" and previous.get("observation_only") is True
              and previous.get("reconciliation_required") is True)
    if (previous.get("stage") != "implementation" or not (previous.get("status") == "running" or marker)
            or not isinstance(previous.get("repo"), str) or not previous["repo"]
            or not isinstance(previous.get("phase_id"), str)
            or re.fullmatch(r"auto-implement-[0-9a-f]{64}(?:-retry-[1-9][0-9]*)?", previous["phase_id"]) is None
            or previous.get("unresolved_operations") or previous.get("dependency_observation")
            or previous.get("dispatch_observation") or previous.get("last_result") is not None
            or previous.get("deadline_at") is None or deadline_elapsed(previous["deadline_at"])):
        return None
    observation = previous.get("observation")
    if observation is not None and (not marker or observation != {"status": "unavailable", "possibly_live": True}):
        return None
    return previous


def reviewer_observation_request(record):
    """Select one stopped or interrupted whole-repository reviewer observation."""
    if not isinstance(record, dict):
        return None
    previous = record.get("last_result") if record.get("status") == "stopped" else record
    if not isinstance(previous, dict):
        return None
    marker = (previous.get("status") == "uncertain" and previous.get("observation_only") is True
              and previous.get("reconciliation_required") is True)
    if (previous.get("stage") != "review" or not (previous.get("status") == "running" or marker)
            or not isinstance(previous.get("repo"), str) or not previous["repo"]
            or not isinstance(previous.get("phase_id"), str)
            or re.fullmatch(r"auto-review-[0-9a-f]{64}(?:-retry-[1-9][0-9]*)?", previous["phase_id"]) is None
            or previous.get("unresolved_operations") or previous.get("dependency_observation")
            or previous.get("dispatch_observation") or previous.get("last_result") is not None
            or previous.get("deadline_at") is None or deadline_elapsed(previous["deadline_at"])):
        return None
    observation = previous.get("observation")
    if observation is not None and (not marker or observation != {"status": "unavailable", "possibly_live": True}):
        return None
    return previous


def reviewer_handoff_request(record):
    if not isinstance(record, dict):
        return None
    previous = record.get("last_result") if record.get("status") in {"stopped", "interrupted"} else record
    if (not isinstance(previous, dict) or previous.get("status") != "running"
            or previous.get("stage") != "review-handoff" or previous.get("observation_only") is not False
            or previous.get("reconciliation_required") is True or previous.get("phase_id") is not None
            or not isinstance(previous.get("repo"), str) or not previous["repo"]
            or not isinstance(previous.get("review_phase_id"), str)
            or re.fullmatch(r"auto-review-[0-9a-f]{64}(?:-retry-[1-9][0-9]*)?", previous["review_phase_id"]) is None
            or not isinstance(previous.get("state_path"), str)
            or previous.get("deadline_at") is None or deadline_elapsed(previous["deadline_at"])):
        return None
    return previous


def verify_reviewer_handoff(contract, value, previous, *, allow_exhausted=False):
    repo, identifier = previous["repo"], previous["review_phase_id"]
    if repo not in value["repos"]:
        raise ValueError("Reviewer handoff names an unknown repository")
    events = workflow.history(Path(contract).parent / repo, value)
    expected_review = str(Path(contract).parent / "reviews" / repo / identifier / "review.json")
    if not events or str(events[-1][1]) != previous["state_path"]:
        raise ValueError("Reviewer handoff differs from the current lifecycle state")
    if workflow.validate_history(str(contract), repo).get("status") != "valid":
        raise ValueError("Reviewer handoff history cannot be verified")
    if events[-1][2].get("status") == "pre-review-passed":
        state_hash = workflow.guarded_sha(events[-1][1], value)
        base = "auto-review-" + state_hash
        match = re.fullmatch(re.escape(base) + r"(?:-retry-([1-9][0-9]*))?", identifier)
        limit = (value.get("autonomy") or {}).get("technical_retries", 0)
        if match is None or type(limit) is not int:
            raise ValueError("Reviewer retry is outside the original technical budget")
        number = int(match.group(1) or 0)
        if (number < limit if allow_exhausted else number >= limit):
            raise ValueError("Reviewer retry is outside the original technical budget")
        config_path = Path(contract).parent / "operations" / "supervisor-config.json"
        runtime.guard(contract, [config_path])
        config, _ = journal.read(config_path)
        end_path = Path(contract).parent / "telemetry" / (identifier + "-end.json")
        runtime.guard(contract, [end_path])
        end, end_hash = journal.read(end_path)
        if not isinstance(config, dict) or config.get("contract_path") != str(contract) or not isinstance(end, dict):
            raise ValueError("Reviewer retry evidence is invalid")
        selected, selected_number, stopped = schedule.review.select_attempt(
            config["project_root"], contract, value, repo, state_hash, events[-1][2], observe_phase_id=identifier,
            require_existing=True)
        if selected != identifier or selected_number != number or stopped is not None:
            raise ValueError("Reviewer retry history does not authorize this attempt")
        recorded = schedule.review.phase.finish(config["project_root"], contract, identifier,
                                                status=end.get("status"), autonomous_deadline=True,
                                                require_existing=True)
        if journal.read(end_path)[1] != end_hash:
            raise ValueError("Reviewer failure phase changed during observation")
        if recorded.get("status") != "recorded":
            raise ValueError("Reviewer retry has no confirmed technical failure")
        failure = schedule.review.technical_failure(recorded["observation"], recorded["phase"], contract=contract)
        if failure is None:
            raise ValueError("Reviewer retry has no confirmed technical failure")
        return {"failure": failure, "technical_retries_used": min(number, limit), "technical_retries_limit": limit,
                "observation": recorded["observation"]}
    if allow_exhausted:
        raise ValueError("Reviewer failure does not match the current lifecycle state")
    if (events[-1][2].get("status") not in {"reviewed", "needs-fix"}
            or events[-1][2].get("review_path") != expected_review):
        raise ValueError("Reviewer handoff differs from the current lifecycle state")


def author_handoff_request(record):
    if not isinstance(record, dict):
        return None
    previous = record.get("last_result") if record.get("status") in {"stopped", "interrupted"} else record
    if (not isinstance(previous, dict) or previous.get("status") != "running"
            or previous.get("stage") != "implementation-handoff" or previous.get("observation_only") is not False
            or previous.get("reconciliation_required") is True or previous.get("phase_id") is not None
            or not isinstance(previous.get("repo"), str) or not previous["repo"]
            or not isinstance(previous.get("author_phase_id"), str)
            or re.fullmatch(r"auto-implement-[0-9a-f]{64}(?:-retry-[1-9][0-9]*)?", previous["author_phase_id"]) is None
            or not isinstance(previous.get("state_path"), str)
            or previous.get("deadline_at") is None or deadline_elapsed(previous["deadline_at"])):
        return None
    return previous


def verify_author_handoff(contract, value, previous, *, allow_exhausted=False):
    repo, identifier = previous["repo"], previous["author_phase_id"]
    if repo not in value["repos"]:
        raise ValueError("Author handoff names an unknown repository")
    events = workflow.history(Path(contract).parent / repo, value)
    if not events or str(events[-1][1]) != previous["state_path"]:
        raise ValueError("Author handoff differs from the current lifecycle state")
    if workflow.validate_history(str(contract), repo).get("status") != "valid":
        raise ValueError("Author handoff history cannot be verified")
    if events[-1][2].get("status") == "ready":
        state_hash = workflow.guarded_sha(events[-1][1], value)
        base = "auto-implement-" + state_hash
        match = re.fullmatch(re.escape(base) + r"(?:-retry-([1-9][0-9]*))?", identifier)
        if match is None:
            raise ValueError("Author retry does not bind the current ready state")
        number = int(match.group(1) or 0)
        config_path = Path(contract).parent / "operations" / "supervisor-config.json"
        end_path = Path(contract).parent / "telemetry" / (identifier + "-end.json")
        runtime.guard(contract, [config_path, end_path])
        config, _ = journal.read(config_path)
        end, end_hash = journal.read(end_path)
        if not isinstance(config, dict) or config.get("contract_path") != str(contract) or not isinstance(end, dict):
            raise ValueError("Author retry evidence is invalid")
        selected, selected_number, stopped = schedule.implementation.select_attempt(
            config["project_root"], contract, value, repo, events[-1][1], events[-1][2],
            observe_phase_id=identifier, require_existing=True)
        if selected != identifier or selected_number != number or stopped is not None:
            raise ValueError("Author retry history does not authorize this attempt")
        counts = schedule.implementation.previous_retry_counts(contract, value, repo, events[-1][1], number)
        limit = (value.get("autonomy") or {}).get("technical_retries", 0)
        scope_limit = (value.get("autonomy") or {}).get("scope_reconciliation_retries", 0)
        if (type(limit) is not int or type(scope_limit) is not int
                or not 0 <= counts["technical_retries_used"] <= limit
                or not 0 <= counts["scope_reconciliation_retries_used"] <= scope_limit):
            raise ValueError("Author retry exceeds an original budget")
        recorded = schedule.implementation.phase.finish(config["project_root"], contract, identifier,
            status=end.get("status"), checkpoint_path=end.get("checkpoint_path"), autonomous_deadline=True,
            require_existing=True)
        if journal.read(end_path)[1] != end_hash or recorded.get("status") != "recorded":
            raise ValueError("Author failure phase changed during observation")
        evidence = Path(contract).parent / repo / "author" / identifier / "evidence"
        failure = schedule.implementation.retry.technical_failure(recorded["observation"], evidence=evidence)
        if (failure is None and end.get("status") == "blocked"
                and value.get("telemetry_policy", {}).get("non_git_inventory_required")
                and schedule.implementation.retry.completed_handoff(recorded["observation"])):
            task_path, _ = schedule.implementation.prepare_task(Path(config["project_root"]), Path(contract), value, repo,
                                                               events[-1][2], identifier, allow_create=False)
            metadata = Path(contract).parent / "run.json"
            runtime.guard(contract, [metadata])
            _, metadata_hash = journal.read(metadata)
            agent = schedule.implementation.phase.agent_operation.load_task(
                Path(contract).parent / "operations", identifier, check_live_role=False)
            prefix = schedule.implementation.response.bound_prompt(value, repo, events[-1][1], events[-1][2],
                                                                    task_path, metadata_hash)
            if not isinstance(agent.get("prompt"), str) or not agent["prompt"].startswith(prefix):
                raise ValueError("Author task does not bind the original scope")
            scope_observation = schedule.implementation.observe_scope_reconciliation(config["project_root"], task_path)
            failure = "scope-reconciliation"
        else:
            scope_observation = None
        if failure is None:
            raise ValueError("Author retry has no confirmed recoverable failure")
        scope_failure = failure == "scope-reconciliation"
        used = counts["scope_reconciliation_retries_used" if scope_failure else "technical_retries_used"]
        allowed = scope_limit if scope_failure else limit
        if (used < allowed if allow_exhausted else used >= allowed):
            raise ValueError("Author retry is outside the applicable original budget")
        return {"failure": failure, "technical_retries_limit": limit,
                "scope_reconciliation_retries_limit": scope_limit, "observation": recorded["observation"],
                **({"scope_observation": scope_observation} if scope_observation is not None else {}), **counts}
    if (allow_exhausted or events[-1][2].get("status") != "implemented"
            or events[-1][2].get("implementation_phase_id") != identifier):
        raise ValueError("Author handoff differs from the current lifecycle state")


def verify_recorded_recovery_budget(value, saved, entries):
    autonomy = value.get("autonomy") or {}
    limit = autonomy.get("recovery_retries", 0)
    recorded_limit = saved.get("recovery_retries_limit")
    used = saved.get("recovery_retries_used")
    minimum = saved.get("recovery_retries_used_at_least")
    if (type(limit) is not int or limit < 0 or len(entries) > limit
            or (recorded_limit is not None and (type(recorded_limit) is not int or recorded_limit != limit))
            or (used is not None and (type(used) is not int or used < 0 or used > len(entries)))
            or (minimum is not None and (type(minimum) is not int or minimum < 0 or minimum > len(entries)))
            or (type(used) is int and type(minimum) is int and minimum > used)):
        raise ValueError("Recorded recovery budget conflicts with the original ledger")
    for name in ("technical_retries", "scope_reconciliation_retries"):
        original = autonomy.get(name, 0)
        recorded = saved.get(name + "_limit")
        spent = saved.get(name + "_used")
        if (type(original) is not int or original < 0
                or (recorded is not None and (type(recorded) is not int or recorded != original))
                or (spent is not None and (type(spent) is not int or spent < 0 or spent > original))
                or (name == "technical_retries" and spent is not None and spent != original)):
            raise ValueError("Recorded " + name + " budget conflicts with the original contract")


def verify_bound_host_recovery(contract, value, saved, *, require_correction):
    """Recheck an exhausted author or reviewer launch and its recovery ledger."""
    binding = runtime.state.controller_binding.current()
    runtime.guard(contract, [Path(__file__).with_name("status_diagnosis.py"),
                             Path(__file__).with_name("recovery_ledger.py")])
    journal.guard_bound_worker_imports(journal.policy_access(require_cached=True), binding)
    diagnosis = load("status_diagnosis")
    ledger = load("recovery_ledger")
    diagnostic = diagnosis.attach(saved)["diagnosis"]
    entries, verified, error = diagnosis.retired_host_snapshot(
        contract, value, diagnostic, ledger, workflow, journal, runtime, bound=True, recorded=saved)
    if error is not None:
        raise error
    if verified is None:
        raise ValueError("Retired host operation cannot be verified")
    verify_recorded_recovery_budget(value, saved, entries)
    deadline = journal.autonomous_deadline(str(contract))
    if (deadline is None or saved.get("deadline_at") != deadline.isoformat()
            or datetime.now(timezone.utc) >= deadline):
        raise ValueError("Original host operation deadline cannot be verified")
    if require_correction:
        matching = [entry for entry in entries if entry[0].get("blocker") == saved.get("blocker")]
        if (not matching or any(entry[3] is None for entry in entries)
                or matching[-1][3].get("status") != "available"):
            raise ValueError("Host correction is not confirmed available")
        audited = diagnosis.attach_budget(saved, str(contract), workflow, journal, runtime)["diagnosis"]
        evidence = audited.get("evidence", {})
        if (audited.get("next_action") != "resume" or audited.get("budget_error")
                or audited.get("deadline_expired") or audited.get("deadline_audit_error")
                or evidence.get("verified_retirement") != verified
                or evidence.get("recovery_result", {}).get("result_path") != str(matching[-1][4])):
            raise ValueError("Host recovery budget or evidence requires reconciliation")
    return verified, entries


def missing_host_blocker(error):
    result = {"status": "blocked", "stage": "agent-dispatch", "reason": error.strerror,
              "diagnostic": {"executable": error.filename, "condition": "missing-or-not-executable"}}
    for attribute in ("phase_id", "repo", "slice_id"):
        value = getattr(error, attribute, None)
        if value is not None:
            result[attribute] = value
    if getattr(error, "phase", None) is not None:
        result["diagnostic"]["phase"] = error.phase
    return result


def deadline_elapsed(value):
    if value is None:
        return False
    try:
        parsed = journal.parse_deadline(value)
        return parsed is None or datetime.now(timezone.utc) >= parsed
    except (ValueError, TypeError, OverflowError):
        return True


def unavailable_controller_status(reason, *, recorded=None):
    result = {"status": "uncertain", "reason": reason, "reconciliation_required": True, "next_action": "observe",
              "observation": {"status": "unavailable", "possibly_live": True}}
    if recorded is not None:
        if valid_controller_status(recorded):
            result["last_result"] = recorded
        else:
            result["recorded_status_evidence"] = recorded
    return result


def missing_controller_lock_status(directory, reason):
    try:
        recorded = (journal.read_at(directory, "supervisor-status.json")[0]
                    if journal.exists_at(directory, "supervisor-status.json") else None)
    except (OSError, ValueError, TypeError):
        recorded = None
    return unavailable_controller_status(reason, recorded=recorded)


def orphaned_attribution_status(parent, directory, value):
    """Refuse a new controller when attribution evidence has no status marker."""
    pattern = re.compile(r"(auto-slice-check-attribution-[0-9a-f]{64}-[0-9a-f]{64})(?:[.-].+)")
    telemetry = directory.parent / "telemetry"
    try:
        workflow.guard_path(directory, value, scope=True)
        workflow.guard_path(telemetry, value, scope=True)
        names = os.listdir(parent) if parent is not None else []
        try:
            with workflow.state.open_directory(telemetry) as telemetry_fd:
                names.extend(os.listdir(telemetry_fd))
        except FileNotFoundError:
            pass
        identifiers = sorted({match.group(1) for name in names if (match := pattern.fullmatch(name))})
    except (OSError, ValueError, TypeError):
        return unavailable_controller_status("Attribution evidence cannot be safely inspected; reconciliation is required")
    if not identifiers:
        return None
    result = unavailable_controller_status("Attribution evidence exists without a controller status; observe it first")
    result["stage"] = "slice-check-attribution"
    if len(identifiers) == 1:
        result["phase_id"] = identifiers[0]
    result["unresolved_operations"] = [
        {"operation": identifier, "observation": {"status": "unavailable", "possibly_live": True}}
        for identifier in identifiers
    ]
    return result


def valid_controller_status(record):
    """Reject malformed controller wrappers before they can authorize a restart."""
    def valid_observation(observation):
        for _ in range(64):
            if observation is None:
                return True
            if not isinstance(observation, dict):
                return False
            if "possibly_live" in observation and type(observation["possibly_live"]) is not bool:
                return False
            for field in ("status", "binding_status"):
                if field in observation and observation[field] is not None and not isinstance(observation[field], str):
                    return False
            process = observation.get("process")
            if process is not None and (not isinstance(process, dict) or
                    (process.get("status") is not None and not isinstance(process["status"], str))):
                return False
            observation = observation.get("observation")
        return False

    allowed = {"running", "stopping", "stopped", "interrupted", "uncertain", "blocked", "completed",
               "initialized", "ready", "implemented", "edited-unverified", "preflight-blocked",
               "pre-review-passed", "needs-fix", "reviewed", "reviewed-with-findings", "gates-passed",
               "verified", "accepted", "slice-gate-passed", "handoff", "capped", "attributed", "observed",
               "passed", "recorded", "prepared", "not-needed"}
    for _ in range(64):
        if not isinstance(record, dict) or not isinstance(record.get("status"), str) or record["status"] not in allowed:
            return False
        for field in ("reconciliation_required", "observation_only"):
            if field in record and type(record[field]) is not bool:
                return False
        for field in ("stage", "repo", "slice_id", "phase_id", "next_action", "reason"):
            if field in record and record[field] is not None and not isinstance(record[field], str):
                return False
        for field in ("observation", "dependency_observation", "previous_observation", "failed_check_observation",
                      "dispatch_observation"):
            if (field == "observation" and isinstance(record.get(field), str)
                    and record.get("stage") in {"scenario-before", "scenario-after"}
                    and record.get("scenario_observation") == record[field]
                    and record[field] in {"reproduced", "not-reproduced", "unexpected-failure", "unavailable",
                                          "interrupted", "failed", "unverified", "observed-success"}):
                continue
            if not valid_observation(record.get(field)):
                return False
        if "unresolved_operations" in record and (not isinstance(record["unresolved_operations"], list)
                or not all(isinstance(item, dict) for item in record["unresolved_operations"])):
            return False
        if any(not valid_observation(item.get("observation")) for item in record.get("unresolved_operations", [])):
            return False
        if any(any(field in item and item[field] is not None and not isinstance(item[field], str)
                   for field in ("operation", "error")) for item in record.get("unresolved_operations", [])):
            return False
        nested = record.get("last_result")
        if nested is None:
            return True
        record = nested
    return False


def has_unresolved_attribution(record):
    for _ in range(64):
        if not isinstance(record, dict):
            return False
        if (record.get("stage") == "slice-check-attribution" and
                (record.get("status") in {"running", "uncertain"} or record.get("observation_only") is True
                 or record.get("reconciliation_required") is True)):
            return True
        record = record.get("last_result")
    return True


def has_unconfirmed_observation(record):
    for depth in range(64):
        if not isinstance(record, dict):
            return False
        if record.get("observation_only") is True or (depth > 0 and record.get("reconciliation_required") is True):
            return True
        if (record.get("status") in {"running", "uncertain"} and isinstance(record.get("phase_id"), str)
                and not isinstance(record.get("observation"), dict)):
            return True
        if (isinstance(record.get("phase_id"), str) and record.get("reason") in {
                "Scenario worker did not publish an intent; reconciliation is required",
                "Static checker did not publish an intent; reconciliation is required"}):
            return True
        if (record.get("stage") in {"scenario-before", "scenario-after"}
                and isinstance(record.get("observation"), str)):
            return True
        # A saved snapshot, even one labelled "finished" or "verified", is
        # not a current observation under the original controller binding.
        if any(isinstance(record.get(key), dict) for key in ("observation", "dependency_observation",
               "previous_observation", "failed_check_observation", "dispatch_observation")):
            return True
        if record.get("unresolved_operations"):
            return True
        record = record.get("last_result")
    return True


def observed_operation_requires_reconciliation(record):
    return {"status": "uncertain", "recorded_status": record["status"], "last_result": record,
            "reason": "A recorded worker observation requires reconciliation before controller restart",
            "reconciliation_required": True, "next_action": "observe",
            "observation": {"status": "unavailable", "possibly_live": True}}


def paths(contract, *, inherited_policy=(), expected_sha256=None):
    contract = Path(contract)
    if not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Supervisor requires an absolute contract.json path")
    directory = contract.parent / "operations"
    names = ("supervisor.lock", "supervisor-control.lock", "supervisor-request.lock", "supervisor-guard.lock", "supervisor-guard-binding.json", "supervisor-stop.json", "supervisor-status.json",
             "supervisor-config.json", "supervisor-stderr", "scheduler-start.json")
    runtime.guard(contract, [directory, *(directory / name for name in names)], inherited_policy=inherited_policy,
                  expected_sha256=expected_sha256)
    return directory


def lock_file(directory, name, *, create=True):
    fd = (journal.descriptor_paths.open_shared_file(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory)
          if create else os.open(name, os.O_RDWR | os.O_NOFOLLOW, dir_fd=directory))
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise ValueError("Invalid supervisor control file")
        return fd
    except BaseException:
        os.close(fd)
        raise


def verify_controller_lock(directory, fd):
    info = os.fstat(fd)
    named = os.stat("supervisor.lock", dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(named.st_mode) or not os.path.samestat(info, named):
        raise ValueError("Supervisor lock was replaced")
    if not journal.exists_at(directory, "supervisor-config.json"):
        return
    config, _ = journal.read_at(directory, "supervisor-config.json")
    if (not isinstance(config, dict) or config.get("lock_device") != info.st_dev
            or config.get("lock_inode") != info.st_ino):
        raise ValueError("Supervisor lock was replaced")


def verify_control_lock(directory, fd):
    info = os.fstat(fd)
    named = os.stat("supervisor-control.lock", dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(named.st_mode) or not os.path.samestat(info, named):
        raise ValueError("Supervisor control lock was replaced")
    if not journal.exists_at(directory, "supervisor-config.json"):
        return
    config, _ = journal.read_at(directory, "supervisor-config.json")
    if (not isinstance(config, dict) or config.get("control_device") != info.st_dev
            or config.get("control_inode") != info.st_ino):
        raise ValueError("Supervisor control lock was replaced")


def acquire_request_lock(directory):
    """Serialize short start/stop decisions without waiting behind a controller step."""
    fd = lock_file(directory, "supervisor-request.lock")
    try:
        until = time.monotonic() + 2
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise TimeoutError("Supervisor request lock is busy")
                time.sleep(.02)
        verify_request_lock(directory, fd)
        return fd
    except BaseException:
        os.close(fd)
        raise


def verify_request_lock(directory, fd):
    named = os.stat("supervisor-request.lock", dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(named.st_mode) or not os.path.samestat(named, os.fstat(fd)):
        raise ValueError("Supervisor request lock was replaced")


def first_start_cancellation(parent, directory, contract, value, *, inherited_policy=(), expected_sha256=None):
    """Verify a stop recorded while the first start still held its control lock."""
    stop_path = directory / "supervisor-stop.json"
    runtime.guard(contract, [stop_path], inherited_policy=inherited_policy, expected_sha256=expected_sha256)
    stop, stop_sha = journal.read_at(parent, stop_path.name)
    name = "supervisor-first-cancelled-" + stop_sha + ".json"
    runtime.guard(contract, [directory / name, directory / "supervisor-control.lock", directory / "scheduler-start.json"],
                  inherited_policy=inherited_policy, expected_sha256=expected_sha256)
    record, _ = journal.read_at(parent, name)
    control = os.stat("supervisor-control.lock", dir_fd=parent, follow_symlinks=False)
    scheduler_sha = (journal.read_at(parent, "scheduler-start.json")[1]
                     if journal.exists_at(parent, "scheduler-start.json") else None)
    expected = {"schema_version": 1, "contract_sha256": workflow.guarded_sha(contract, value),
                "stop_sha256": stop_sha, "scheduler_sha256": scheduler_sha,
                "control_device": control.st_dev, "control_inode": control.st_ino}
    if not isinstance(stop, dict) or not isinstance(stop.get("requested_at"), str) or record != expected:
        raise ValueError("First-start cancellation cannot be verified")
    return expected


def record_first_start_cancellation(parent, directory, contract, value, request, control, *, inherited_policy=(), expected_sha256=None):
    """Record that no controller was created while the first start held control."""
    stop, stop_sha = journal.read_at(parent, "supervisor-stop.json")
    if not isinstance(stop, dict) or not isinstance(stop.get("requested_at"), str):
        raise ValueError("Invalid first-start stop request")
    scheduler_sha = (journal.read_at(parent, "scheduler-start.json")[1]
                     if journal.exists_at(parent, "scheduler-start.json") else None)
    info = os.fstat(control)
    record = {"schema_version": 1, "contract_sha256": workflow.guarded_sha(contract, value),
              "stop_sha256": stop_sha, "scheduler_sha256": scheduler_sha,
              "control_device": info.st_dev, "control_inode": info.st_ino}
    name = "supervisor-first-cancelled-" + stop_sha + ".json"
    runtime.guard(contract, [directory / name], inherited_policy=inherited_policy, expected_sha256=expected_sha256)
    def verify_cancel():
        verify_request_lock(parent, request)
        verify_control_lock(parent, control)
        current_scheduler = (journal.read_at(parent, "scheduler-start.json")[1]
                             if journal.exists_at(parent, "scheduler-start.json") else None)
        if (journal.read_at(parent, "supervisor-stop.json")[1] != stop_sha or current_scheduler != scheduler_sha
                or workflow.guarded_sha(contract, value) != record["contract_sha256"]
                or any(journal.exists_at(parent, item) for item in
                       ("supervisor.lock", "supervisor-status.json", "supervisor-config.json",
                        "supervisor-guard-binding.json", "supervisor-guard.lock"))):
            raise ValueError("First-start cancellation evidence changed")
    journal.publish_at(parent, name, record,
        guard=lambda item: runtime.guard(contract, [directory / item], inherited_policy=inherited_policy,
                                         expected_sha256=expected_sha256), before_link=verify_cancel)
    verify_cancel()
    return {"status": "stopped", "reason": "Stop requested before controller creation", "stop_request_may_exist": True}


def verify_guard_lock(directory, fd):
    try:
        named = os.stat("supervisor-guard.lock", dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError as error:
        raise ValueError("Supervisor guard lock changed: lock is missing") from error
    if not stat.S_ISREG(named.st_mode) or not os.path.samestat(named, os.fstat(fd)):
        raise ValueError("Supervisor guard lock was replaced")
    if journal.exists_at(directory, "supervisor-guard-binding.json"):
        binding, _ = journal.read_at(directory, "supervisor-guard-binding.json")
        if binding != {"schema_version": 1, "device": named.st_dev, "inode": named.st_ino}:
            raise ValueError("Supervisor guard lock was replaced")
    if journal.exists_at(directory, "supervisor-config.json"):
        config, _ = journal.read_at(directory, "supervisor-config.json")
        if not isinstance(config, dict):
            raise ValueError("Invalid supervisor configuration")
        if "guard_device" in config or "guard_inode" in config:
            if (config.get("guard_device") != named.st_dev or config.get("guard_inode") != named.st_ino
                    or not journal.exists_at(directory, "supervisor-guard-binding.json")):
                raise ValueError("Supervisor guard lock was replaced")


def legacy_guard_config(directory):
    """Recognize configurations created before guard identity was recorded."""
    if not journal.exists_at(directory, "supervisor-config.json"):
        return False
    config, _ = journal.read_at(directory, "supervisor-config.json")
    return isinstance(config, dict) and "guard_device" not in config and "guard_inode" not in config


def verify_guard_evidence(directory, *, config_exists, guard_bound, config_sha256, guard_sha256):
    for name, exists, digest in (("supervisor-config.json", config_exists, config_sha256),
                                 ("supervisor-guard-binding.json", guard_bound, guard_sha256)):
        if journal.exists_at(directory, name) != exists:
            raise ValueError("Supervisor guard evidence changed")
        if exists and journal.read_at(directory, name)[1] != digest:
            raise ValueError("Supervisor guard evidence changed")


def verify_available_guard(directory, fd, *, config_exists, guard_bound, config_sha256, guard_sha256):
    options = {"config_exists": config_exists, "guard_bound": guard_bound,
               "config_sha256": config_sha256, "guard_sha256": guard_sha256}
    verify_guard_evidence(directory, **options)
    named = os.stat("supervisor-guard.lock", dir_fd=directory, follow_symlinks=False)
    info = os.fstat(fd)
    if not stat.S_ISREG(named.st_mode) or not os.path.samestat(named, info):
        raise ValueError("Supervisor guard lock was replaced")
    if guard_bound:
        verify_guard_lock(directory, fd)
    elif config_exists:
        config, _ = journal.read_at(directory, "supervisor-config.json")
        if not isinstance(config, dict):
            raise ValueError("Invalid supervisor configuration")
        if "guard_device" in config or "guard_inode" in config:
            if config.get("guard_device") != info.st_dev or config.get("guard_inode") != info.st_ino:
                raise ValueError("Supervisor guard lock was replaced")
    verify_guard_evidence(directory, **options)


def publish_stop(parent, directory, contract, *, before_link=None):
    try:
        options = {"before_link": before_link} if before_link is not None else {}
        journal.publish_at(parent, "supervisor-stop.json", {"requested_at": datetime.now(timezone.utc).isoformat()},
                           guard=lambda name: runtime.guard(contract, [directory / name]), **options)
    except FileExistsError:
        existing, _ = journal.read_at(parent, "supervisor-stop.json")
        if not isinstance(existing, dict) or not isinstance(existing.get("requested_at"), str):
            raise ValueError("Invalid supervisor stop request")


def atomic_status(directory, directory_path, contract, value, *, inherited_policy=(), expected_sha256=None):
    name = ".supervisor-" + secrets.token_hex(16) + ".tmp"
    runtime.guard(contract, [directory_path / name, directory_path / "supervisor-status.json"],
                  inherited_policy=inherited_policy, expected_sha256=expected_sha256)
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, "supervisor-status.json", src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            pass


def retain_unresolved_attribution(directory, record):
    if not journal.exists_at(directory, "supervisor-status.json"):
        return record
    previous, _ = journal.read_at(directory, "supervisor-status.json")
    if journal.unresolved_attribution_status(previous, include_running=True) is None:
        return record
    return {**record, "last_result": previous, "reconciliation_required": True, "next_action": "observe"}


def observe_controller_launch(parent, directory, contract, value, *, inherited_policy=(), expected_sha256=None):
    """Check the last recorded launch without creating history or dispatching work."""
    launch_dir = directory / "supervisor-launch"
    module = Path(__file__).with_name("controller_launch_fence.py")
    runtime.guard(contract, [launch_dir, module], inherited_policy=inherited_policy, expected_sha256=expected_sha256)
    policies = workflow.read_policy(value)
    workflow.state.guard_excluded_paths(launch_dir, policies, scope=True, pinned=bool(policies))
    if not workflow.guarded_exists(launch_dir, value):
        return {"status": "absent"}
    config, config_sha = journal.read_at(parent, "supervisor-config.json")
    if (not isinstance(config, dict) or config.get("contract_sha256") != workflow.guarded_sha(contract, value)
            or (expected_sha256 is not None and config.get("contract_sha256") != expected_sha256)):
        raise ValueError("Controller configuration does not bind its launch history")
    deadline = journal.autonomous_deadline(str(contract))
    if deadline is None:
        raise ValueError("Controller launch history has no original deadline")
    status_record, status_sha = (journal.read_at(parent, "supervisor-status.json")
                                 if journal.exists_at(parent, "supervisor-status.json") else (None, None))
    fence = load("controller_launch_fence")
    result = fence.observe(launch_dir, workflow=workflow, journal=journal,
        guard=lambda name: runtime.guard(contract, [launch_dir / name], inherited_policy=inherited_policy,
                                        expected_sha256=expected_sha256),
        contract_sha256=config["contract_sha256"], config_sha256=config_sha,
        deadline_at=deadline.isoformat(), status_sha256=status_sha)
    if result.get("status") == "failed":
        recovery = result.get("recovery")
        if not isinstance(recovery, dict) or set(recovery) != {"status", "path", "sha256", "used", "limit"}:
            raise ValueError("Failed launch has no auditable retry budget")
        path = Path(recovery["path"])
        root = directory / "controller-recovery"
        if not path.is_absolute() or not path.is_relative_to(root):
            raise ValueError("Failed launch retry evidence has an invalid path")
        runtime.guard(contract, [path], inherited_policy=inherited_policy, expected_sha256=expected_sha256)
        attempt, digest = journal.read(path)
        limit = value.get("autonomy", {}).get("technical_retries")
        number = attempt.get("attempt") if isinstance(attempt, dict) else None
        if (digest != recovery["sha256"] or type(number) is not int or type(limit) is not int
                or attempt.get("event_key") != result["intent_sha256"] or attempt.get("contract_sha256") != config["contract_sha256"]
                or recovery["limit"] != limit or recovery["used"] != min(number, limit)
                or recovery["status"] != ("running" if number <= limit else "blocked")):
            raise ValueError("Failed launch retry budget changed")
    return result


def start(project_root, contract_path, host, executable, *, expected_status=None, expected_contract_sha256=None,
          inherited_policy=(), expected_config_sha256=None):
    """Start one detached controller for an already prepared autonomous contract."""
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or host not in {"codex", "claude"} or not Path(executable).is_absolute():
        raise ValueError("Supervisor requires an absolute project and executable and an identified host")
    if expected_config_sha256 is not None and (not isinstance(expected_config_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", expected_config_sha256) is None or expected_contract_sha256 is None):
        raise ValueError("Controller resume requires the original contract and configuration hashes")
    directory = paths(contract, inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    guard = Path(__file__).resolve().with_name("supervisor_guard.py")
    emergency = Path(__file__).resolve().with_name("supervisor_emergency_guard.py")
    recovery = Path(__file__).resolve().with_name("supervisor_guard_recovery.py")
    anchor = Path(__file__).resolve().with_name("supervisor_anchor.py")
    runtime.guard(contract, [project, Path(executable), Path(__file__).resolve(), Path(sys.executable), guard, emergency, recovery, anchor],
                  inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    if not guard.is_file() or not emergency.is_file() or not recovery.is_file() or not anchor.is_file():
        raise ValueError("Supervisor deadline guard is missing")
    if expected_contract_sha256 is not None and journal.file_sha256(contract) != expected_contract_sha256:
        raise ValueError("Bootstrap target contract changed before controller validation")
    value = workflow.contract(str(contract), inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    if value.get("autonomy") is not None:
        schedule.require_review_policy(value)
    with workflow.state.open_directory(directory, create=True) as parent:
        request = acquire_request_lock(parent)
        try:
            control_exists = journal.exists_at(parent, "supervisor-control.lock")
            saved_control = any(journal.exists_at(parent, name) for name in
                                ("supervisor-status.json", "supervisor-config.json", "supervisor-guard-binding.json",
                                 "supervisor-guard.lock", "supervisor.lock", "supervisor-stop.json"))
            if not control_exists and saved_control:
                os.close(request)
                return missing_controller_lock_status(parent, "Supervisor control lock is missing; start requires reconciliation")
            control = lock_file(parent, "supervisor-control.lock", create=not control_exists)
        except (OSError, ValueError, TypeError):
            os.close(request)
            return missing_controller_lock_status(parent, "Supervisor control lock cannot be verified; start requires reconciliation")
        except BaseException:
            os.close(request)
            raise
        try:
            try:
                verify_control_lock(parent, control)
            except (OSError, ValueError, TypeError):
                return missing_controller_lock_status(parent, "Supervisor control lock changed; start requires reconciliation")
            try:
                fcntl.flock(control, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError("Supervisor is already running") from error
            try:
                verify_control_lock(parent, control)
            except (OSError, ValueError, TypeError):
                return missing_controller_lock_status(parent, "Supervisor control lock changed; start requires reconciliation")
            try:
                try:
                    status_exists_for_scan = journal.exists_at(parent, "supervisor-status.json")
                except (OSError, ValueError, TypeError):
                    return unavailable_controller_status("Saved supervisor status cannot be inspected; reconciliation is required")
                if not status_exists_for_scan:
                    unresolved = orphaned_attribution_status(parent, directory, value)
                    if unresolved is not None:
                        return unresolved
                controller_exists = journal.exists_at(parent, "supervisor.lock")
                prevalidated_first_start = False
                if not controller_exists:
                    try:
                        status_exists = journal.exists_at(parent, "supervisor-status.json")
                        config_exists = journal.exists_at(parent, "supervisor-config.json")
                        guard_bound = journal.exists_at(parent, "supervisor-guard-binding.json")
                        guard_exists = journal.exists_at(parent, "supervisor-guard.lock")
                        stop_exists = journal.exists_at(parent, "supervisor-stop.json")
                        if stop_exists and not (status_exists or config_exists or guard_bound or guard_exists):
                            first_start_cancellation(parent, directory, contract, value,
                                inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
                            os.unlink("supervisor-stop.json", dir_fd=parent)
                            stop_exists = False
                        if status_exists or config_exists or guard_bound or guard_exists or stop_exists:
                            recorded = journal.read_at(parent, "supervisor-status.json")[0] if status_exists else None
                            return unavailable_controller_status("Saved supervisor lock is missing; operation requires reconciliation",
                                                                 recorded=recorded)
                    except (OSError, ValueError, TypeError) as error:
                        return unavailable_controller_status("Saved supervisor evidence is unreadable: " + str(error))
                    # Keep the control lock but release the short request lock
                    # while validating a first start, so stop can record intent.
                    os.close(request)
                    request = None
                    try:
                        initial_deadline = schedule.binding(contract, value, datetime.now(timezone.utc),
                                                            inherited_policy=inherited_policy,
                                                            expected_contract_sha256=expected_contract_sha256)
                        if datetime.now(timezone.utc) >= initial_deadline:
                            raise ValueError("Autonomous deadline reached")
                        if not Path(executable).is_file() or not os.access(executable, os.X_OK):
                            raise ValueError("Selected host executable is missing or not executable")
                        schedule.review.ensure_models(project, contract, host, inherited_policy=inherited_policy,
                                                      expected_contract_sha256=expected_contract_sha256)
                    except Exception:
                        request = acquire_request_lock(parent)
                        verify_request_lock(parent, request)
                        verify_control_lock(parent, control)
                        if journal.exists_at(parent, "supervisor-stop.json"):
                            return record_first_start_cancellation(parent, directory, contract, value, request, control,
                                inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
                        raise
                    request = acquire_request_lock(parent)
                    verify_request_lock(parent, request)
                    verify_control_lock(parent, control)
                    if (journal.exists_at(parent, "supervisor-stop.json") and not any(journal.exists_at(parent, name) for name in
                            ("supervisor.lock", "supervisor-status.json", "supervisor-config.json",
                             "supervisor-guard-binding.json", "supervisor-guard.lock"))):
                        return record_first_start_cancellation(parent, directory, contract, value, request, control,
                            inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
                    if any(journal.exists_at(parent, name) for name in
                           ("supervisor.lock", "supervisor-status.json", "supervisor-config.json",
                            "supervisor-guard-binding.json", "supervisor-guard.lock", "supervisor-stop.json")):
                        return missing_controller_lock_status(parent, "Controller evidence changed before first start; reconciliation is required")
                    unresolved = orphaned_attribution_status(parent, directory, value)
                    if unresolved is not None:
                        return unresolved
                    prevalidated_first_start = True
                try:
                    lock = (lock_file(parent, "supervisor.lock", create=False) if controller_exists
                            else lock_file(parent, "supervisor.lock"))
                except FileNotFoundError:
                    return missing_controller_lock_status(parent, "Saved supervisor lock disappeared; operation requires reconciliation")
                except OSError:
                    return missing_controller_lock_status(parent, "Supervisor lock cannot be opened; operation requires reconciliation")
                except ValueError:
                    if controller_exists:
                        return missing_controller_lock_status(parent, "Saved supervisor lock is invalid; operation requires reconciliation")
                    raise
                guard_anchor = None
                try:
                    try:
                        verify_controller_lock(parent, lock)
                    except (OSError, ValueError, TypeError):
                        os.close(lock)
                        return missing_controller_lock_status(parent, "Saved supervisor lock changed; operation requires reconciliation")
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError as error:
                        raise ValueError("Supervisor is already running") from error
                    try:
                        status_exists = journal.exists_at(parent, "supervisor-status.json")
                    except (OSError, ValueError, TypeError) as error:
                        os.close(lock)
                        return unavailable_controller_status("Saved controller status is unreadable: " + str(error))
                    try:
                        config_exists = journal.exists_at(parent, "supervisor-config.json")
                    except (OSError, ValueError, TypeError) as error:
                        os.close(lock)
                        return unavailable_controller_status("Saved controller configuration is unreadable: " + str(error))
                    if not status_exists and config_exists:
                        try:
                            launch = observe_controller_launch(parent, directory, contract, value,
                                inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
                        except (OSError, ValueError, TypeError, KeyError):
                            launch = {"status": "uncertain"}
                        if launch.get("status") not in {"cancelled", "failed"}:
                            os.close(lock)
                            return unavailable_controller_status("Saved controller status is missing; operation requires reconciliation")
                        if launch.get("status") == "failed" and launch["recovery"]["status"] != "running":
                            os.close(lock)
                            return {"status": "blocked", "reason": "Controller launch retry budget exhausted",
                                    "next_action": "inspect-evidence", "launch_observation": launch}
                    saved = None
                    preflight_resume = False
                    dependency_resume = False
                    attribution_resume = False
                    author_resume = False
                    handoff_resume = False
                    reviewer_resume = False
                    review_handoff_resume = False
                    operation_resume = False
                    host_resume = False
                    if status_exists:
                        try:
                            saved, _ = journal.read_at(parent, "supervisor-status.json")
                        except (OSError, ValueError, TypeError) as error:
                            os.close(lock)
                            return unavailable_controller_status("Saved controller status is unreadable: " + str(error))
                        if not valid_controller_status(saved):
                            os.close(lock)
                            return unavailable_controller_status("Saved controller status is invalid; operation requires reconciliation",
                                                                 recorded=saved)
                        attribution_resume = (expected_contract_sha256 is not None and expected_config_sha256 is not None
                                              and stopped_attribution_observation(saved) is not None)
                        author_resume = (expected_contract_sha256 is not None and expected_config_sha256 is not None
                                         and author_observation_request(saved) is not None)
                        handoff_resume = (expected_contract_sha256 is not None and expected_config_sha256 is not None
                                          and author_handoff_request(saved) is not None)
                        reviewer_resume = (expected_contract_sha256 is not None and expected_config_sha256 is not None
                                           and reviewer_observation_request(saved) is not None)
                        review_handoff_resume = (expected_contract_sha256 is not None and expected_config_sha256 is not None
                                                 and reviewer_handoff_request(saved) is not None)
                        operation_resume = (expected_contract_sha256 is not None and expected_config_sha256 is not None
                                        and operation_observation_request(saved) is not None)
                        if has_unresolved_attribution(saved) and not attribution_resume:
                            os.close(lock)
                            return {**saved, "status": "uncertain", "recorded_status": saved["status"],
                                    "last_result": saved,
                                    "observation": {"status": "unavailable", "possibly_live": True},
                                    "reconciliation_required": True, "next_action": "observe",
                                    "reason": "Attribution resume requires the original controller policy binding"}
                        preflight_resume = (expected_config_sha256 is not None and saved.get("status") == "blocked"
                            and saved.get("stage") == "preflight" and saved.get("phase_status") == "failed"
                            and isinstance(saved.get("phase_id"), str) and isinstance(saved.get("repo"), str))
                        dependency_resume = (expected_config_sha256 is not None and saved.get("status") == "blocked"
                            and ((saved.get("stage") in {"pre-review", "gates"}
                                  and saved.get("reason") == "Declared check dependency is unavailable")
                                 or (saved.get("stage") in {"scenario-before", "scenario-after"}
                                     and saved.get("reason") == "Declared scenario dependency is unavailable")))
                        host_resume = (expected_contract_sha256 is not None and expected_config_sha256 is not None
                            and saved.get("status") == "blocked"
                            and saved.get("stage") in {"review", "implementation"} and saved.get("failure") == "pre-intent"
                            and isinstance(saved.get("blocker"), str))
                        if expected_config_sha256 is not None and saved.get("stage") in {"review", "implementation"} and not (host_resume or author_resume or reviewer_resume):
                            os.close(lock)
                            return observed_operation_requires_reconciliation(saved)
                        if has_unconfirmed_observation(saved) and not (preflight_resume or dependency_resume or attribution_resume or host_resume or author_resume or handoff_resume or reviewer_resume or review_handoff_resume or operation_resume):
                            os.close(lock)
                            return observed_operation_requires_reconciliation(saved)
                        if isinstance(saved, dict) and saved.get("reconciliation_required") is True and not (author_resume or reviewer_resume or operation_resume):
                            os.close(lock)
                            return saved
                        if (not attribution_resume and isinstance(saved, dict) and saved.get("status") == "stopped"
                                and journal.unresolved_attribution_status(saved, include_running=True) is not None):
                            os.close(lock)
                            return {**saved, "reconciliation_required": True, "next_action": "observe",
                                    "reason": "Attribution resume requires the original controller policy binding"}
                        if (not attribution_resume and (journal.unresolved_attribution_status(saved) is not None
                                or (isinstance(saved, dict) and saved.get("status") != "stopped" and
                                    journal.unresolved_attribution_status(saved, include_running=True) is not None))):
                            os.close(lock)
                            return {**saved, "reconciliation_required": True, "next_action": "observe"}
                    if expected_status is not None:
                        previous = (expected_status.get("last_result") if expected_status.get("status") == "interrupted"
                                    else None if expected_status.get("status") == "not-started" else expected_status)
                        try:
                            current_exists = journal.exists_at(parent, "supervisor-status.json")
                            current = journal.read_at(parent, "supervisor-status.json")[0] if current_exists else None
                        except (OSError, ValueError, TypeError):
                            os.close(lock)
                            return unavailable_controller_status("Changed controller status is unreadable; operation requires reconciliation",
                                                                 recorded=saved)
                        if current_exists != status_exists or current != previous or current != saved:
                            os.close(lock)
                            if isinstance(current, dict):
                                if not valid_controller_status(current):
                                    return {**unavailable_controller_status("Changed controller status is invalid; operation requires reconciliation",
                                                                            recorded=current),
                                            "previous_status_evidence": saved}
                                if has_unresolved_attribution(current) or has_unconfirmed_observation(current):
                                    return {**observed_operation_requires_reconciliation(current),
                                            "previous_status_evidence": saved}
                                if current.get("reconciliation_required") is True or current.get("observation_only") is True:
                                    return {**unavailable_controller_status("Changed controller status requires reconciliation",
                                                                            recorded=current),
                                            "previous_status_evidence": saved}
                                if current.get("status") in {"blocked", "stopped", "completed"}:
                                    return {**unavailable_controller_status("Controller status changed; guard requires reconciliation",
                                                                            recorded=current),
                                            "previous_status_evidence": saved}
                            return {"status": "uncertain", "reason": "Controller status changed before start",
                                    "reconciliation_required": True, "next_action": "observe",
                                    "last_result": saved, "current_status_evidence": current, "current_status_exists": current_exists,
                                    "expected_status_evidence": expected_status}
                    if (expected_contract_sha256 is not None
                            and workflow.guarded_sha(contract, value) != expected_contract_sha256):
                        raise ValueError("Bootstrap target contract changed before controller start")
                    def guard_failure(reason):
                        if saved is not None:
                            return unavailable_controller_status(reason, recorded=saved)
                        return missing_controller_lock_status(parent, reason)
                    try:
                        guard_exists = journal.exists_at(parent, "supervisor-guard.lock")
                        guard_bound = journal.exists_at(parent, "supervisor-guard-binding.json")
                        controller_saved = status_exists or journal.exists_at(parent, "supervisor-config.json")
                    except (OSError, ValueError, TypeError):
                        os.close(lock)
                        return guard_failure("Supervisor guard evidence is unreadable; start requires reconciliation")
                    if controller_saved and not guard_bound and not legacy_guard_config(parent):
                        os.close(lock)
                        return guard_failure("Original supervisor guard binding is missing; start requires reconciliation")
                    if not guard_exists and (controller_exists or controller_saved or guard_bound):
                        os.close(lock)
                        return guard_failure("Supervisor guard lock is missing; start requires reconciliation")
                    try:
                        guard_lock = lock_file(parent, "supervisor-guard.lock", create=not guard_exists)
                    except (OSError, ValueError):
                        os.close(lock)
                        return guard_failure("Supervisor guard lock cannot be verified; start requires reconciliation")
                    try:
                        try:
                            fcntl.flock(guard_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError as error:
                            raise ValueError("Supervisor is already running") from error
                        verify_guard_lock(parent, guard_lock)
                        guard_info = os.fstat(guard_lock)
                        try:
                            journal.publish_at(parent, "supervisor-guard-binding.json",
                                {"schema_version": 1, "device": guard_info.st_dev, "inode": guard_info.st_ino},
                                guard=lambda name: runtime.guard(contract, [directory / name], inherited_policy=inherited_policy,
                                                                 expected_sha256=expected_contract_sha256))
                        except FileExistsError:
                            verify_guard_lock(parent, guard_lock)
                        try:
                            guard_anchor = lock_file(parent, "supervisor-guard.lock", create=False)
                            verify_guard_lock(parent, guard_anchor)
                            if not os.path.samestat(os.fstat(guard_lock), os.fstat(guard_anchor)):
                                raise ValueError("Supervisor guard lock changed")
                        except (OSError, ValueError, TypeError):
                            if guard_anchor is not None:
                                os.close(guard_anchor)
                                guard_anchor = None
                            os.close(lock)
                            return guard_failure("Supervisor guard lock changed; start requires reconciliation")
                    finally:
                        os.close(guard_lock)
                    def verify_preflight_resume(*, allow_stop=False):
                        if not (preflight_resume or dependency_resume or attribution_resume or host_resume or author_resume or handoff_resume or reviewer_resume or review_handoff_resume or operation_resume):
                            return
                        verify_request_lock(parent, request)
                        verify_control_lock(parent, control)
                        verify_controller_lock(parent, lock)
                        verify_guard_lock(parent, guard_anchor)
                        current_config, current_config_hash = journal.read_at(parent, "supervisor-config.json")
                        current_status, _ = journal.read_at(parent, "supervisor-status.json")
                        if (current_config_hash != expected_config_sha256 or not isinstance(current_config, dict)
                                or current_config.get("contract_sha256") != expected_contract_sha256
                                or current_config.get("project_root") != str(project) or current_status != saved
                                or (not allow_stop and journal.exists_at(parent, "supervisor-stop.json"))):
                            raise ValueError("Original controller selection or stop request changed")
                        with runtime.state.controller_binding.scope(contract, inherited_policy, expected_contract_sha256):
                            if operation_resume:
                                previous = operation_observation_request(current_status)
                                original_deadline = journal.autonomous_deadline(str(contract))
                                if (previous is None or original_deadline is None
                                        or journal.parse_deadline(previous["deadline_at"]) != original_deadline
                                        or previous["repo"] not in value["repos"]):
                                    raise ValueError("Original operation observation cannot be safely resumed")
                                return
                            if review_handoff_resume:
                                previous = reviewer_handoff_request(current_status)
                                original_deadline = journal.autonomous_deadline(str(contract))
                                if (previous is None or original_deadline is None
                                        or journal.parse_deadline(previous["deadline_at"]) != original_deadline):
                                    raise ValueError("Original reviewer handoff cannot be safely resumed")
                                verify_reviewer_handoff(contract, value, previous)
                                return
                            if reviewer_resume:
                                previous = reviewer_observation_request(current_status)
                                original_deadline = journal.autonomous_deadline(str(contract))
                                if (previous is None or original_deadline is None
                                        or journal.parse_deadline(previous["deadline_at"]) != original_deadline
                                        or previous["repo"] not in value["repos"]):
                                    raise ValueError("Original reviewer observation cannot be safely resumed")
                                return
                            if handoff_resume:
                                previous = author_handoff_request(current_status)
                                original_deadline = journal.autonomous_deadline(str(contract))
                                if (previous is None or original_deadline is None
                                        or journal.parse_deadline(previous["deadline_at"]) != original_deadline):
                                    raise ValueError("Original author handoff cannot be safely resumed")
                                verify_author_handoff(contract, value, previous)
                                return
                            if author_resume:
                                previous = author_observation_request(current_status)
                                original_deadline = journal.autonomous_deadline(str(contract))
                                if (previous is None or original_deadline is None
                                        or journal.parse_deadline(previous["deadline_at"]) != original_deadline
                                        or previous["repo"] not in value["repos"]):
                                    raise ValueError("Original author observation cannot be safely resumed")
                                return
                            if attribution_resume:
                                previous = stopped_attribution_observation(current_status)
                                original_deadline = journal.autonomous_deadline(str(contract))
                                if (previous is None or original_deadline is None
                                        or journal.parse_deadline(previous["deadline_at"]) != original_deadline
                                        or workflow.read_policy(value)):
                                    raise ValueError("Original attribution observation cannot be safely resumed")
                                return
                            if host_resume:
                                verify_bound_host_recovery(contract, value, saved, require_correction=True)
                                return
                            if dependency_resume:
                                diagnosis = load("status_diagnosis")
                                ledger = load("recovery_ledger")
                                observer = (diagnosis.observe_bound_failed_scenario
                                            if saved.get("stage") in {"scenario-before", "scenario-after"}
                                            else diagnosis.observe_bound_unavailable_check)
                                kwargs = {"workflow": workflow, "journal": journal, "runtime": runtime}
                                context = (observer(project, contract, value, saved, ledger=ledger, **kwargs)
                                           if saved.get("stage") in {"scenario-before", "scenario-after"}
                                           else observer(project, contract, value, saved, ledger, **kwargs))
                                with context as (_, verify):
                                    verify()
                                    entries = ledger.history(contract, value, workflow=workflow, journal=journal,
                                                             runtime=runtime, verify_binding=True)
                                    matching = [entry for entry in entries if entry[0]["blocker"] == saved.get("blocker")]
                                    if (not matching or any(entry[3] is None for entry in entries)
                                            or matching[-1][3].get("status") != "available"):
                                        raise ValueError("Dependency correction is not confirmed available")
                                    verify()
                                return
                            launch_path = directory / (saved["phase_id"] + "-worker-request.json")
                            runtime.guard(contract, [launch_path], inherited_policy=inherited_policy,
                                          expected_sha256=expected_contract_sha256)
                            launch, _ = journal.read(launch_path)
                            prior = saved.get("observation")
                            intent = prior.get("intent") if isinstance(prior, dict) else None
                            historical = (isinstance(launch, dict) and isinstance(intent, dict)
                                and "worker_binding_sha256" not in launch and "worker_lock_sha256" not in launch
                                and "worker_binding_sha256" not in intent and not intent.get("binding_handoff_required"))
                            if historical:
                                runtime.guard(contract, [directory / (saved["phase_id"] + suffix) for suffix in
                                    (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr")],
                                    inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
                            observed = (journal.inspect(directory, saved["phase_id"]) if historical
                                        else journal.inspect_current(directory, saved["phase_id"]))
                            if observed != saved.get("observation") or observed.get("status") != "finished":
                                raise ValueError("Original preflight worker is not confirmed complete")
                            result = schedule.gates.record_preflight_recovery(project, contract, saved["repo"],
                                "Resume recorded recovery", inherited_policy=inherited_policy,
                                expected_contract_sha256=expected_contract_sha256, rejoin_only=True,
                                host_verifier=lambda: verify_request_lock(parent, request))
                            marker, _ = journal.read(Path(result["recovery_path"]))
                            if not isinstance(marker, dict) or marker.get("prior_phase") != saved["phase_id"]:
                                raise ValueError("Preflight recovery names a different failed operation")
                    try:
                        verify_preflight_resume(allow_stop=attribution_resume or author_resume or handoff_resume or reviewer_resume or review_handoff_resume or operation_resume)
                    except (OSError, ValueError, TypeError, KeyError) as error:
                        if guard_anchor is not None:
                            os.close(guard_anchor)
                            guard_anchor = None
                        os.close(lock)
                        return {**observed_operation_requires_reconciliation(saved), "reason": str(error)}
                    if journal.exists_at(parent, "supervisor-stop.json"):
                        try:
                            launch = observe_controller_launch(parent, directory, contract, value,
                                inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
                            if launch.get("status") == "uncertain":
                                raise ValueError(launch["reason"])
                        except (OSError, ValueError, TypeError, KeyError) as error:
                            if guard_anchor is not None:
                                os.close(guard_anchor)
                                guard_anchor = None
                            os.close(lock)
                            return {**unavailable_controller_status("Controller launch requires reconciliation: " + str(error),
                                                                    recorded=saved), "stop_request_may_exist": True}
                        os.unlink("supervisor-stop.json", dir_fd=parent)
                    verify_request_lock(parent, request)
                except BaseException:
                    if guard_anchor is not None:
                        os.close(guard_anchor)
                    os.close(lock)
                    raise
            finally:
                if request is not None:
                    os.close(request)
                request = None
            try:
                history = load("supervisor_guard_recovery").inspect(contract, expected_contract_sha256 or workflow.guarded_sha(contract, value),
                            workflow=workflow, journal=journal, runtime=runtime, inherited_policy=inherited_policy)
                if history["attempts"] > history["limit"]:
                    raise ValueError("Supervisor deadline guard retries exhausted")
                deadline = schedule.binding(contract, value, datetime.now(timezone.utc), inherited_policy=inherited_policy,
                                            expected_contract_sha256=expected_contract_sha256)
                if datetime.now(timezone.utc) >= deadline:
                    raise ValueError("Autonomous deadline reached")
                if not journal.exists_at(parent, "supervisor-config.json") and not prevalidated_first_start:
                    if not Path(executable).is_file() or not os.access(executable, os.X_OK):
                        raise ValueError("Selected host executable is missing or not executable")
                    schedule.review.ensure_models(project, contract, host, inherited_policy=inherited_policy,
                                                  expected_contract_sha256=expected_contract_sha256)
                config = {"schema_version": 1, "project_root": str(project), "contract_path": str(contract),
                          "contract_sha256": workflow.guarded_sha(contract, value), "host": host,
                          "executable": executable, "lock_device": os.fstat(lock).st_dev,
                          "lock_inode": os.fstat(lock).st_ino, "control_device": os.fstat(control).st_dev,
                          "control_inode": os.fstat(control).st_ino, "guard_device": guard_info.st_dev,
                          "guard_inode": guard_info.st_ino}
                if expected_contract_sha256 is not None and config["contract_sha256"] != expected_contract_sha256:
                    raise ValueError("Bootstrap target contract changed before controller start")
                try:
                    journal.publish_at(parent, "supervisor-config.json", config,
                                       guard=lambda name: runtime.guard(contract, [directory / name], inherited_policy=inherited_policy,
                                                                        expected_sha256=expected_contract_sha256))
                except FileExistsError:
                    existing, _ = journal.read_at(parent, "supervisor-config.json")
                    legacy = {key: item for key, item in config.items() if key not in {"guard_device", "guard_inode"}}
                    if existing not in (config, legacy):
                        raise ValueError("Supervisor configuration differs from the original run")
                    config = existing
                stored_config, config_sha256 = journal.read_at(parent, "supervisor-config.json")
                if stored_config != config or (expected_config_sha256 is not None and config_sha256 != expected_config_sha256):
                    return unavailable_controller_status("Supervisor configuration changed before launch; operation requires reconciliation",
                                                         recorded=saved)
                # Record the launch before creating a child. If process creation or
                # its response is lost, the next request must reconcile this intent.
                request = acquire_request_lock(parent)
                verify_request_lock(parent, request)
                launch_dir = directory / "supervisor-launch"
                launch_module = Path(__file__).with_name("controller_launch_fence.py")
                runtime.guard(contract, [launch_dir, launch_module], inherited_policy=inherited_policy,
                              expected_sha256=expected_contract_sha256)
                policies = workflow.read_policy(value)
                workflow.state.guard_excluded_paths(launch_dir, policies, scope=True, pinned=bool(policies))
                fence = load("controller_launch_fence")
                status_sha256 = journal.read_at(parent, "supervisor-status.json")[1] if status_exists else None
                def verify_launch(*, check_status, check_request=True, allow_stop=False, check_deadline=True):
                    if check_request:
                        verify_request_lock(parent, request)
                    verify_controller_lock(parent, lock)
                    verify_control_lock(parent, control)
                    verify_guard_lock(parent, guard_anchor)
                    current_config, current_hash = journal.read_at(parent, "supervisor-config.json")
                    if (current_config != config or current_hash != config_sha256
                            or (not allow_stop and journal.exists_at(parent, "supervisor-stop.json"))):
                        raise ValueError("Controller configuration or stop request changed during launch")
                    if check_status:
                        present = journal.exists_at(parent, "supervisor-status.json")
                        current, digest = journal.read_at(parent, "supervisor-status.json") if present else (None, None)
                        if present != status_exists or current != saved or digest != status_sha256:
                            raise ValueError("Controller status changed before launch")
                        verify_preflight_resume()
                    if check_deadline and datetime.now(timezone.utc) >= deadline:
                        raise ValueError("Autonomous deadline reached before controller launch")
                def guard_launch(name):
                    runtime.guard(contract, [launch_dir / name], inherited_policy=inherited_policy,
                                  expected_sha256=expected_contract_sha256)
                try:
                    last_launch = observe_controller_launch(parent, directory, contract, value,
                        inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
                    if last_launch.get("status") == "failed" and last_launch["recovery"]["status"] != "running":
                        return {"status": "blocked", "reason": "Controller launch retry budget exhausted",
                                "next_action": "inspect-evidence", "launch_observation": last_launch,
                                "controller_retries_used": last_launch["recovery"]["used"],
                                "controller_retries_limit": last_launch["recovery"]["limit"]}
                    if journal.exists_at(parent, "supervisor-stop.json"):
                        reference = fence.reserve(launch_dir, workflow=workflow, journal=journal,
                            guard=guard_launch, verify=lambda: verify_launch(check_status=False, allow_stop=True,
                                                                            check_deadline=False),
                            contract_sha256=config["contract_sha256"], config_sha256=config_sha256,
                            deadline_at=deadline.isoformat(), status_sha256=status_sha256)
                        fence.confirm(launch_dir, reference, None, workflow=workflow, journal=journal,
                            guard=guard_launch, verify=lambda: verify_launch(check_status=False, allow_stop=True,
                                                                            check_deadline=False), outcome="cancelled")
                        return {"status": "stopped", "reason": "Stop requested before controller dispatch",
                                "stop_request_may_exist": True, "controller_config_sha256": config_sha256}
                    launch_reference = fence.reserve(launch_dir, workflow=workflow, journal=journal,
                        guard=guard_launch, verify=lambda: verify_launch(check_status=True),
                        contract_sha256=config["contract_sha256"], config_sha256=config_sha256,
                        deadline_at=deadline.isoformat(), status_sha256=status_sha256,
                        reconcile=bool(preflight_resume or dependency_resume or host_resume))
                except (OSError, ValueError, TypeError) as error:
                    return unavailable_controller_status("Controller launch requires reconciliation: " + str(error),
                                                         recorded=saved)
                def record_failed_launch(error):
                    nonlocal request
                    try:
                        if request is None:
                            request = acquire_request_lock(parent)
                        verify_launch(check_status=False, allow_stop=True, check_deadline=False)
                        recovery_module = Path(__file__).with_name("controller_recovery.py")
                        runtime.guard(contract, [recovery_module], inherited_policy=inherited_policy,
                                      expected_sha256=expected_contract_sha256)
                        budget = load("controller_recovery").record(contract, config["contract_sha256"], error,
                            workflow=workflow, journal=journal, runtime=runtime,
                            event_key=launch_reference["intent_sha256"], inherited_policy=inherited_policy)
                        recovery_path = Path(budget["controller_recovery_path"])
                        recovery = {"status": budget["status"], "path": str(recovery_path),
                                    "sha256": workflow.guarded_sha(recovery_path, value),
                                    "used": budget["controller_retries_used"], "limit": budget["controller_retries_limit"]}
                        fence.confirm(launch_dir, launch_reference, None, workflow=workflow, journal=journal,
                            guard=guard_launch, verify=lambda: verify_launch(check_status=False, allow_stop=True,
                                                                            check_deadline=False), outcome="failed", recovery=recovery)
                    except (OSError, ValueError, TypeError, TimeoutError) as confirmation_error:
                        return unavailable_controller_status("Failed controller launch requires reconciliation: " + str(confirmation_error),
                                                             recorded=saved)
                    return {"status": "blocked", "reason": "Controller could not be started: " + str(error),
                            "next_action": "resume" if recovery["status"] == "running" else "inspect-evidence",
                            "controller_retries_used": recovery["used"], "controller_retries_limit": recovery["limit"],
                            "controller_recovery_path": recovery["path"], "controller_config_sha256": config_sha256}
                try:
                    runtime.guard(contract, [directory / "supervisor-stderr"], inherited_policy=inherited_policy,
                                  expected_sha256=expected_contract_sha256)
                    log = lock_file(parent, "supervisor-stderr")
                except (OSError, ValueError) as error:
                    return record_failed_launch(error)
                try:
                    os.lseek(log, 0, os.SEEK_END)
                    try:
                        verify_controller_lock(parent, lock)
                        verify_control_lock(parent, control)
                        verify_guard_lock(parent, guard_anchor)
                    except (OSError, ValueError, TypeError):
                        return unavailable_controller_status("Supervisor lock changed before launch; operation requires reconciliation",
                                                             recorded=saved)
                    try:
                        current_exists = journal.exists_at(parent, "supervisor-status.json")
                        current = journal.read_at(parent, "supervisor-status.json")[0] if current_exists else None
                    except (OSError, ValueError, TypeError):
                        return unavailable_controller_status("Controller status is unreadable before launch; operation requires reconciliation",
                                                             recorded=saved)
                    if current_exists != status_exists or current != saved or (current_exists and not valid_controller_status(current)):
                        return {**unavailable_controller_status("Controller status changed before launch; operation requires reconciliation",
                                                                recorded=saved), "current_status_evidence": current,
                                "current_status_exists": current_exists}
                    if datetime.now(timezone.utc) >= deadline:
                        raise ValueError("Autonomous deadline reached before controller launch")
                    verify_launch(check_status=True)
                    os.close(request)
                    request = None
                    try:
                        process = subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).resolve()),
                                                    "--worker", str(lock)], stdin=subprocess.PIPE,
                                                   stdout=subprocess.DEVNULL, stderr=log, start_new_session=True,
                                                   pass_fds=(lock,))
                    except OSError as error:
                        if error.errno is None:
                            raise
                        return record_failed_launch(error)
                finally:
                    os.close(log)
                try:
                    # The child reads its configuration before doing work. Stop
                    # may be recorded while Popen is in progress; do not deliver
                    # the configuration if that happened.
                    request = acquire_request_lock(parent)
                    verify_request_lock(parent, request)
                    if journal.exists_at(parent, "supervisor-stop.json"):
                        try:
                            process.stdin.close()
                            try:
                                process.terminate()
                            except ProcessLookupError:
                                pass
                            try:
                                process.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                process.kill()
                                process.wait(timeout=5)
                            fence.confirm(launch_dir, launch_reference, process.pid, workflow=workflow, journal=journal,
                                guard=guard_launch, verify=lambda: verify_launch(check_status=False, allow_stop=True,
                                                                                check_deadline=False), outcome="cancelled")
                        except (OSError, ValueError, TypeError, subprocess.TimeoutExpired) as error:
                            return {**unavailable_controller_status("Stopped launch requires reconciliation: " + str(error),
                                                                    recorded=saved), "pid": process.pid}
                        return {"status": "stopped", "reason": "Stop requested before controller dispatch",
                                "stop_request_may_exist": True, "controller_config_sha256": config_sha256}
                    payload = {"config": config, "inherited_policy": inherited_policy} if inherited_policy else config
                    process.stdin.write(json.dumps(payload).encode())
                    process.stdin.close()
                    threading.Thread(target=process.wait, daemon=True).start()
                except BaseException:
                    try:
                        process.terminate()
                    except ProcessLookupError:
                        pass
                    process.wait()
                    raise
                finally:
                    if request is not None:
                        os.close(request)
                        request = None
                try:
                    fence.confirm(launch_dir, launch_reference, process.pid, workflow=workflow, journal=journal,
                                  guard=guard_launch, verify=lambda: verify_launch(check_status=False, check_request=False,
                                                                                 allow_stop=True, check_deadline=False))
                except (OSError, ValueError, TypeError) as error:
                    return {**unavailable_controller_status("Controller launch confirmation requires reconciliation: " + str(error),
                                                            recorded=saved), "pid": process.pid}
                try:
                    verify_controller_lock(parent, lock)
                    verify_control_lock(parent, control)
                    verify_guard_lock(parent, guard_anchor)
                    current_config, current_config_sha256 = journal.read_at(parent, "supervisor-config.json")
                    if current_config != config or current_config_sha256 != config_sha256:
                        raise ValueError("Supervisor configuration changed during launch")
                except (OSError, ValueError, TypeError):
                    return {**unavailable_controller_status("Supervisor lock changed after launch; operation requires reconciliation",
                                                            recorded=saved),
                            "pid": process.pid}
                if expected_contract_sha256 is not None:
                    try:
                        runtime.guard(contract, [], inherited_policy=inherited_policy,
                                      expected_sha256=expected_contract_sha256)
                    except (OSError, ValueError) as error:
                        return {"status": "uncertain", "pid": process.pid,
                                "reason": "Controller was launched but its contract binding needs reconciliation: " + str(error)}
                try:
                    verify_controller_lock(parent, lock)
                    verify_control_lock(parent, control)
                    verify_guard_lock(parent, guard_anchor)
                    current_config, current_config_sha256 = journal.read_at(parent, "supervisor-config.json")
                    if current_config != config or current_config_sha256 != config_sha256:
                        raise ValueError("Supervisor configuration changed before launch response")
                except (OSError, ValueError, TypeError):
                    return {**unavailable_controller_status("Supervisor lock changed before launch response; operation requires reconciliation",
                                                            recorded=saved), "pid": process.pid}
                return {"status": "stopping" if journal.exists_at(parent, "supervisor-stop.json") else "running",
                        "pid": process.pid, "deadline_at": deadline.isoformat(),
                        "controller_config_sha256": config_sha256}
            finally:
                if guard_anchor is not None:
                    os.close(guard_anchor)
                os.close(lock)
        finally:
            if request is not None:
                os.close(request)
            os.close(control)


def stop(contract_path):
    """Request a graceful controller stop; active guarded operations continue."""
    contract = Path(contract_path)
    directory = paths(contract)
    with workflow.state.open_directory(directory, create=True) as parent:
        try:
            request = acquire_request_lock(parent)
        except (OSError, ValueError, TypeError, TimeoutError):
            return {"status": "uncertain", "reason": "Stop control lock cannot be verified; stop requires reconciliation",
                    "reconciliation_required": True, "next_action": "observe", "stop_request_may_exist": True}
        try:
            def stop_may_exist(attempted):
                if attempted:
                    return True
                try:
                    return journal.exists_at(parent, "supervisor-stop.json")
                except (OSError, ValueError, TypeError):
                    return True
            def stop_uncertain(reason, *, attempted=False):
                return {**missing_controller_lock_status(parent, reason),
                        "stop_request_may_exist": stop_may_exist(attempted)}
            try:
                controller_exists = journal.exists_at(parent, "supervisor.lock")
                config_exists = journal.exists_at(parent, "supervisor-config.json")
                guard_exists = journal.exists_at(parent, "supervisor-guard.lock")
                guard_bound = journal.exists_at(parent, "supervisor-guard-binding.json")
                saved_exists = (journal.exists_at(parent, "supervisor-status.json") or config_exists or guard_bound
                                or journal.exists_at(parent, "supervisor-stop.json"))
                config_sha256 = journal.read_at(parent, "supervisor-config.json")[1] if config_exists else None
                guard_sha256 = journal.read_at(parent, "supervisor-guard-binding.json")[1] if guard_bound else None
            except (OSError, ValueError, TypeError):
                return stop_uncertain("Supervisor lock evidence is unreadable; stop requires reconciliation")
            def verify_stop_guard(fd):
                verify_available_guard(parent, fd, config_exists=config_exists, guard_bound=guard_bound,
                                       config_sha256=config_sha256, guard_sha256=guard_sha256)
            if not controller_exists and not guard_exists and not saved_exists:
                try:
                    verify_request_lock(parent, request)
                    if control_in_progress(parent):
                        control = lock_file(parent, "supervisor-control.lock", create=False)
                        try:
                            def verify_first_start():
                                verify_request_lock(parent, request)
                                verify_control_lock(parent, control)
                                if any(journal.exists_at(parent, name) for name in
                                       ("supervisor.lock", "supervisor-status.json", "supervisor-config.json",
                                        "supervisor-guard-binding.json", "supervisor-guard.lock")):
                                    raise ValueError("First-start evidence changed")
                                try:
                                    fcntl.flock(control, fcntl.LOCK_SH | fcntl.LOCK_NB)
                                except BlockingIOError:
                                    pass
                                else:
                                    fcntl.flock(control, fcntl.LOCK_UN)
                                    raise ValueError("First-start control is no longer active")
                                verify_control_lock(parent, control)
                            verify_first_start()
                            try:
                                publish_stop(parent, directory, contract, before_link=verify_first_start)
                                verify_first_start()
                            except (OSError, ValueError, TypeError):
                                return stop_uncertain("First-start stop requires reconciliation", attempted=True)
                            return {"status": "stopping", "reason": "Stop requested during first-start validation",
                                    "stop_request_may_exist": True}
                        finally:
                            os.close(control)
                except (OSError, ValueError, TypeError):
                    return stop_uncertain("Stop observation requires reconciliation")
                return {"status": "not-running"}
            if not controller_exists and guard_exists:
                attempted = False
                try:
                    guard = lock_file(parent, "supervisor-guard.lock", create=False)
                    try:
                        verify_stop_guard(guard)
                        try:
                            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            def verify_guard_only():
                                verify_request_lock(parent, request)
                                verify_stop_guard(guard)
                            verify_guard_only()
                            attempted = True
                            publish_stop(parent, directory, contract, before_link=verify_guard_only)
                            verify_guard_only()
                            return {**stop_uncertain("Controller lock is missing after stop request", attempted=True),
                                    "status": "stopping"}
                    finally:
                        os.close(guard)
                except (OSError, ValueError, TypeError):
                    return stop_uncertain("Guard-only stop requires reconciliation", attempted=attempted)
                return stop_uncertain("Controller lock is missing; stop requires reconciliation")
            if not controller_exists and saved_exists:
                return stop_uncertain("Saved supervisor lock is missing; stop requires reconciliation")
            try:
                lock = lock_file(parent, "supervisor.lock", create=not controller_exists)
            except (OSError, ValueError):
                return stop_uncertain("Supervisor lock cannot be verified; stop requires reconciliation")
            try:
                try:
                    verify_controller_lock(parent, lock)
                except (OSError, ValueError, TypeError):
                    return stop_uncertain("Supervisor lock changed; stop requires reconciliation")
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    try:
                        verify_controller_lock(parent, lock)
                    except (OSError, ValueError, TypeError):
                        return stop_uncertain("Supervisor lock changed; stop requires reconciliation")
                    guard = None
                    attempted = False
                    try:
                        if guard_exists:
                            guard = lock_file(parent, "supervisor-guard.lock", create=False)
                        elif guard_bound:
                            raise ValueError("Bound guard lock is missing")
                        def verify_controller_request():
                            verify_request_lock(parent, request)
                            verify_controller_lock(parent, lock)
                            if guard is not None:
                                verify_stop_guard(guard)
                            else:
                                verify_guard_evidence(parent, config_exists=config_exists, guard_bound=guard_bound,
                                                      config_sha256=config_sha256, guard_sha256=guard_sha256)
                                if journal.exists_at(parent, "supervisor-guard.lock") != guard_exists:
                                    raise ValueError("Supervisor guard lock changed")
                        verify_controller_request()
                        attempted = True
                        publish_stop(parent, directory, contract, before_link=verify_controller_request)
                        verify_controller_request()
                    except (OSError, ValueError, TypeError):
                        return stop_uncertain("Stop request publication requires reconciliation", attempted=attempted)
                    finally:
                        if guard is not None:
                            os.close(guard)
                    if guard is None or (saved_exists and (not config_exists or (not guard_bound and not legacy_guard_config(parent)))):
                        return {**stop_uncertain("Original guard binding is unavailable after stop request", attempted=True),
                                "status": "stopping"}
                    return {"status": "stopping"}
                try:
                    current_guard_exists = journal.exists_at(parent, "supervisor-guard.lock")
                    current_guard_bound = journal.exists_at(parent, "supervisor-guard-binding.json")
                except (OSError, ValueError, TypeError):
                    return stop_uncertain("Supervisor guard evidence is unreadable; stop requires reconciliation")
                if current_guard_exists != guard_exists or current_guard_bound != guard_bound:
                    return stop_uncertain("Supervisor guard evidence changed; stop requires reconciliation")
                if saved_exists and (not config_exists or (not guard_bound and not legacy_guard_config(parent))):
                    if guard_exists:
                        attempted = False
                        try:
                            guard = lock_file(parent, "supervisor-guard.lock", create=False)
                            try:
                                try:
                                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                                except BlockingIOError:
                                    def verify_unbound_guard():
                                        verify_stop_guard(guard)
                                        verify_controller_lock(parent, lock)
                                        verify_request_lock(parent, request)
                                    verify_unbound_guard()
                                    attempted = True
                                    publish_stop(parent, directory, contract, before_link=verify_unbound_guard)
                                    verify_unbound_guard()
                                    return {**stop_uncertain("Original guard binding is missing after stop request", attempted=True),
                                            "status": "stopping"}
                            finally:
                                os.close(guard)
                        except (OSError, ValueError, TypeError):
                            return stop_uncertain("Unbound guard stop requires reconciliation", attempted=attempted)
                    return stop_uncertain("Original supervisor lock binding is missing; stop requires reconciliation")
                if not guard_exists:
                    return stop_uncertain("Supervisor guard lock is missing; stop requires reconciliation")
                try:
                    guard_lock = lock_file(parent, "supervisor-guard.lock", create=not guard_exists)
                except (OSError, ValueError):
                    return stop_uncertain("Supervisor guard lock cannot be verified; stop requires reconciliation")
                try:
                    try:
                        fcntl.flock(guard_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        try:
                            verify_stop_guard(guard_lock)
                        except (OSError, ValueError, TypeError):
                            return stop_uncertain("Supervisor guard lock changed; stop requires reconciliation")
                        attempted = False
                        try:
                            def verify_bound_guard():
                                verify_request_lock(parent, request)
                                verify_controller_lock(parent, lock)
                                verify_stop_guard(guard_lock)
                            verify_bound_guard()
                            attempted = True
                            publish_stop(parent, directory, contract, before_link=verify_bound_guard)
                        except (OSError, ValueError, TypeError):
                            return stop_uncertain("Stop request publication requires reconciliation", attempted=attempted)
                        try:
                            verify_request_lock(parent, request)
                            verify_controller_lock(parent, lock)
                            verify_stop_guard(guard_lock)
                            return {"status": "stopping"}
                        except (OSError, ValueError, TypeError):
                            return {**stop_uncertain("Supervisor lock changed after stop request", attempted=True),
                                    "status": "stopping"}
                    try:
                        verify_stop_guard(guard_lock)
                        verify_controller_lock(parent, lock)
                        verify_request_lock(parent, request)
                        verify_stop_guard(guard_lock)
                    except (OSError, ValueError, TypeError):
                        return stop_uncertain("Supervisor lock changed; stop requires reconciliation")
                    return {"status": "not-running"}
                finally:
                    os.close(guard_lock)
            finally:
                os.close(lock)
        finally:
            os.close(request)


def control_in_progress(parent):
    """Observe a control request without waiting for it while holding request lock."""
    if not journal.exists_at(parent, "supervisor-control.lock"):
        return False
    control = lock_file(parent, "supervisor-control.lock", create=False)
    try:
        verify_control_lock(parent, control)
        try:
            fcntl.flock(control, fcntl.LOCK_SH | fcntl.LOCK_NB)
            busy = False
        except BlockingIOError:
            busy = True
        verify_control_lock(parent, control)
        return busy
    finally:
        os.close(control)


def status(contract_path, *, inherited_policy=(), expected_config_sha256=None):
    """Report actual lock ownership and the last durable controller result."""
    contract = Path(contract_path)
    directory = paths(contract, inherited_policy=inherited_policy)
    opened = False
    try:
        parent_context = workflow.state.open_directory(directory)
        with parent_context as parent:
            opened = True
            request = acquire_request_lock(parent)
            try:
                try:
                    status_exists_for_scan = journal.exists_at(parent, "supervisor-status.json")
                except (OSError, ValueError, TypeError):
                    return unavailable_controller_status("Saved supervisor status cannot be inspected; reconciliation is required")
                if not status_exists_for_scan:
                    value = workflow.contract(str(contract), inherited_policy=inherited_policy)
                    unresolved = orphaned_attribution_status(parent, directory, value)
                    if unresolved is not None:
                        return unresolved
                try:
                    lock = os.open("supervisor.lock", os.O_RDWR | os.O_NOFOLLOW, dir_fd=parent)
                except FileNotFoundError:
                    try:
                        status_exists = journal.exists_at(parent, "supervisor-status.json")
                        config_exists = journal.exists_at(parent, "supervisor-config.json")
                        guard_bound = journal.exists_at(parent, "supervisor-guard-binding.json")
                        guard_exists = journal.exists_at(parent, "supervisor-guard.lock")
                        stop_exists = journal.exists_at(parent, "supervisor-stop.json")
                        if stop_exists and not (status_exists or config_exists or guard_bound or guard_exists):
                            if expected_config_sha256 is not None:
                                return unavailable_controller_status("Controller configuration is missing; operation requires reconciliation")
                            if control_in_progress(parent):
                                return {"status": "stopping", "reason": "First start is observing the stop request"}
                            value = workflow.contract(str(contract), inherited_policy=inherited_policy)
                            first_start_cancellation(parent, directory, contract, value, inherited_policy=inherited_policy)
                            verify_request_lock(parent, request)
                            return {"status": "stopped", "stage": "pre-start", "reason": "Stop requested before controller creation",
                                    "next_action": "start"}
                        if status_exists or config_exists or guard_bound or guard_exists or stop_exists:
                            record = journal.read_at(parent, "supervisor-status.json")[0] if status_exists else None
                            return unavailable_controller_status("Saved supervisor lock is missing; operation requires reconciliation",
                                                                 recorded=record)
                    except (OSError, ValueError, TypeError) as error:
                        return unavailable_controller_status("Saved supervisor evidence is unreadable: " + str(error))
                    if control_in_progress(parent):
                        return {"status": "uncertain", "reason": "Supervisor control operation is in progress"}
                    return {"status": "not-started"}
                except OSError:
                    return missing_controller_lock_status(parent, "Supervisor lock cannot be opened; operation requires reconciliation")
                guard_lock = None
                try:
                    try:
                        verify_controller_lock(parent, lock)
                    except (OSError, ValueError):
                        return missing_controller_lock_status(parent, "Saved supervisor lock changed; operation requires reconciliation")
                    def report(result, *, verify_result=None):
                        try:
                            verify_controller_lock(parent, lock)
                            verify_guard_lock(parent, guard_lock)
                            verify_request_lock(parent, request)
                            if expected_config_sha256 is not None:
                                selected = runtime.state.controller_binding.current()
                                config, config_hash = journal.read_at(parent, "supervisor-config.json")
                                if (not isinstance(expected_config_sha256, str)
                                        or re.fullmatch(r"[0-9a-f]{64}", expected_config_sha256) is None
                                        or not isinstance(selected, dict) or selected.get("contract_path") != str(contract)
                                        or not isinstance(config, dict) or config_hash != expected_config_sha256
                                        or config.get("contract_path") != str(contract)
                                        or config.get("contract_sha256") != selected.get("contract_sha256")):
                                    raise ValueError("Supervisor configuration differs from the original selection")
                            if verify_result is not None:
                                verify_result()
                                verify_controller_lock(parent, lock)
                                verify_guard_lock(parent, guard_lock)
                                verify_request_lock(parent, request)
                                _, final_config_hash = journal.read_at(parent, "supervisor-config.json")
                                if final_config_hash != expected_config_sha256:
                                    raise ValueError("Supervisor configuration changed during observation")
                        except (OSError, ValueError, TypeError, KeyError) as error:
                            return unavailable_controller_status("Supervisor lock or configuration changed during observation; operation requires reconciliation: " + str(error),
                                                                 recorded=record)
                        return result
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        running = False
                    except BlockingIOError:
                        running = True
                    try:
                        guard_exists = journal.exists_at(parent, "supervisor-guard.lock")
                        guard_bound = journal.exists_at(parent, "supervisor-guard-binding.json")
                        config_exists = journal.exists_at(parent, "supervisor-config.json")
                        saved_guard = journal.exists_at(parent, "supervisor-status.json") or config_exists or guard_bound
                    except (OSError, ValueError, TypeError):
                        return missing_controller_lock_status(parent, "Supervisor guard evidence is unreadable; operation requires reconciliation")
                    if saved_guard and (not config_exists or (not guard_bound and not legacy_guard_config(parent))):
                        return missing_controller_lock_status(parent, "Original supervisor lock binding is missing; operation requires reconciliation")
                    if not guard_exists:
                        return missing_controller_lock_status(parent, "Supervisor guard lock is missing; operation requires reconciliation")
                    try:
                        guard_lock = lock_file(parent, "supervisor-guard.lock", create=not guard_exists)
                    except (OSError, ValueError):
                        return missing_controller_lock_status(parent, "Supervisor guard lock cannot be verified; operation requires reconciliation")
                    try:
                        verify_guard_lock(parent, guard_lock)
                    except (OSError, ValueError, TypeError):
                        return missing_controller_lock_status(parent, "Supervisor guard lock changed; operation requires reconciliation")
                    if not running:
                        try:
                            fcntl.flock(guard_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            running = True
                        try:
                            verify_guard_lock(parent, guard_lock)
                        except (OSError, ValueError, TypeError):
                            return missing_controller_lock_status(parent, "Supervisor guard lock changed; operation requires reconciliation")
                    record = None
                    try:
                        status_exists = journal.exists_at(parent, "supervisor-status.json")
                    except (OSError, ValueError) as error:
                        return unavailable_controller_status("Saved controller status is unreadable: " + str(error))
                    if status_exists:
                        try:
                            record, _ = journal.read_at(parent, "supervisor-status.json")
                        except (OSError, ValueError, TypeError) as error:
                            return report(unavailable_controller_status("Saved controller status is unreadable: " + str(error)))
                        if not valid_controller_status(record):
                            return report(unavailable_controller_status("Saved controller status is invalid; operation requires reconciliation",
                                                                        recorded=record))
                    try:
                        if config_exists and not journal.exists_at(parent, "supervisor-control.lock"):
                            return report(unavailable_controller_status("Supervisor control lock is missing; operation requires reconciliation",
                                                                        recorded=record))
                        control_busy = not running and control_in_progress(parent)
                        verify_request_lock(parent, request)
                    except (OSError, ValueError, TypeError) as error:
                        return report(unavailable_controller_status("Supervisor control observation requires reconciliation: " + str(error),
                                                                    recorded=record))
                    if running:
                        return report({"status": "stopping" if journal.exists_at(parent, "supervisor-stop.json") else "running",
                                       "last_result": record})
                    if control_busy:
                        return report({"status": "uncertain", "reason": "Supervisor control operation is in progress",
                                       "last_result": record})
                    try:
                        launch_dir = directory / "supervisor-launch"
                        runtime.guard(contract, [launch_dir], inherited_policy=inherited_policy)
                        if journal.exists_at(parent, "supervisor-launch"):
                            saved_config, _ = journal.read_at(parent, "supervisor-config.json")
                            selected_sha = saved_config.get("contract_sha256") if isinstance(saved_config, dict) else None
                            value = workflow.contract(str(contract), inherited_policy=inherited_policy,
                                                      expected_sha256=selected_sha)
                            launch = observe_controller_launch(parent, directory, contract, value,
                                inherited_policy=inherited_policy, expected_sha256=selected_sha)
                            if launch.get("status") == "uncertain":
                                return report({**unavailable_controller_status(launch["reason"], recorded=record),
                                               "launch_observation": launch})
                            if launch.get("status") == "cancelled" and journal.exists_at(parent, "supervisor-stop.json"):
                                return report({"status": "stopped", "reason": "Stop requested before controller dispatch",
                                               "last_result": record, "launch_observation": launch})
                            if launch.get("status") == "failed" and record is not None:
                                exhausted = launch["recovery"]["status"] != "running"
                                return report({"status": "blocked" if exhausted else "uncertain",
                                               "reason": "Controller launch retry budget exhausted" if exhausted else "Controller launch failed before dispatch",
                                               "last_result": record, "launch_observation": launch,
                                               "controller_retries_used": launch["recovery"]["used"],
                                               "controller_retries_limit": launch["recovery"]["limit"],
                                               "next_action": "inspect-evidence", "reconciliation_required": not exhausted})
                            if launch.get("status") in {"cancelled", "failed"} and record is None:
                                if launch.get("status") == "failed" and launch["recovery"]["status"] != "running":
                                    return report({"status": "blocked", "reason": "Controller launch retry budget exhausted",
                                                   "next_action": "inspect-evidence", "launch_observation": launch,
                                                   "controller_retries_used": launch["recovery"]["used"],
                                                   "controller_retries_limit": launch["recovery"]["limit"]})
                                return report({"status": "interrupted", "reason": "Controller did not start",
                                               "last_result": None, "launch_observation": launch,
                                               **({"controller_retries_used": launch["recovery"]["used"],
                                                   "controller_retries_limit": launch["recovery"]["limit"]}
                                                  if launch.get("status") == "failed" else {})})
                    except (OSError, ValueError, TypeError, KeyError) as error:
                        return report(unavailable_controller_status("Controller launch history requires reconciliation: " + str(error),
                                                                    recorded=record))
                    if record and has_unresolved_attribution(record):
                        return report({**record, "status": "uncertain", "recorded_status": record["status"],
                                "reconciliation_required": True, "next_action": "observe",
                                "last_result": record,
                                "observation": {"status": "unavailable", "possibly_live": True},
                                "reason": "Attribution resume requires the original controller policy binding"})
                    if record and has_unconfirmed_observation(record):
                        binding = runtime.state.controller_binding.current()
                        if (binding is not None and Path(binding["contract_path"]) == contract
                                and binding.get("contract_sha256") is not None
                                and isinstance(expected_config_sha256, str)
                                and re.fullmatch(r"[0-9a-f]{64}", expected_config_sha256) is not None
                                and record.get("status") == "blocked"
                                and (record.get("stage") in {"preflight", "pre-review", "gates", "scenario-before", "scenario-after"}
                                     or (record.get("stage") in {"review", "implementation"} and record.get("failure") == "pre-intent"
                                         and isinstance(record.get("blocker"), str))
                                     or (record.get("stage") == "review" and isinstance(record.get("phase_id"), str)
                                         and record.get("reason") == "Review technical retries exhausted")
                                     or (record.get("stage") == "implementation" and isinstance(record.get("phase_id"), str)
                                         and record.get("reason") in {"Implementation technical retries exhausted",
                                                                      "Implementation scope reconciliation retries exhausted"}))):
                            control = None
                            try:
                                control = lock_file(parent, "supervisor-control.lock", create=False)
                                fcntl.flock(control, fcntl.LOCK_SH | fcntl.LOCK_NB)
                                verify_control_lock(parent, control)
                                config, config_hash = journal.read_at(parent, "supervisor-config.json")
                                if (not isinstance(config, dict) or config.get("contract_path") != str(contract)
                                        or config.get("contract_sha256") != binding["contract_sha256"]
                                        or config_hash != expected_config_sha256
                                        or not isinstance(config.get("project_root"), str)
                                        or not Path(config["project_root"]).is_absolute()):
                                    raise ValueError("Supervisor configuration differs from the original selection")
                                policies = runtime.normalize_policy(inherited_policy)
                                with runtime.state.controller_binding.scope(contract, policies, binding["contract_sha256"]):
                                    value = workflow.contract(str(contract))
                                    journal.guard_bound_worker_imports(journal.policy_access(require_cached=True), binding)
                                    with ExitStack() as observations:
                                        if record["stage"] == "preflight":
                                            verify = observations.enter_context(schedule.gates.observe_bound_failed_preflight(
                                                Path(config["project_root"]), contract, value, record.get("repo"),
                                                record.get("phase_id"), record))
                                            marker = verify()
                                            projection = ({**record, "preflight_recovery_path": marker,
                                                "preflight_recovery_retries_used": record["preflight_recovery_retries_used"] + 1}
                                                if marker else record)
                                        elif (not (record.get("failure") == "pre-intent" and isinstance(record.get("blocker"), str))
                                              and ((record["stage"] == "review" and record.get("reason") == "Review technical retries exhausted")
                                              or (record["stage"] == "implementation" and record.get("reason") in
                                                  {"Implementation technical retries exhausted", "Implementation scope reconciliation retries exhausted"}))):
                                            repo = record.get("repo")
                                            if repo not in value["repos"]:
                                                raise ValueError("Agent failure names an unknown repository")
                                            events = workflow.history(contract.parent / repo, value)
                                            if not events:
                                                raise ValueError("Agent failure has no lifecycle state")
                                            review_failure = record["stage"] == "review"
                                            handoff = {"repo": repo,
                                                       ("review_phase_id" if review_failure else "author_phase_id"): record["phase_id"],
                                                       "state_path": str(events[-1][1])}
                                            verifier = verify_reviewer_handoff if review_failure else verify_author_handoff
                                            original = verifier(contract, value, handoff, allow_exhausted=True)
                                            if any(record.get(key) != original[key] for key in
                                                   ("failure", "technical_retries_used", "technical_retries_limit")):
                                                raise ValueError("Agent failure differs from recorded evidence")
                                            if not review_failure and any(record.get(key) is not None and record[key] != original[key] for key in
                                                    ("scope_reconciliation_retries_used", "scope_reconciliation_retries_limit")):
                                                raise ValueError("Author scope budget differs from recorded evidence")
                                            projection = {**record, "observation": original["observation"],
                                                          "observation_only": False}
                                            if not review_failure:
                                                projection.update({key: original[key] for key in
                                                    ("scope_reconciliation_retries_used", "scope_reconciliation_retries_limit")})
                                                scope_observation = original.get("scope_observation")
                                                if scope_observation is not None:
                                                    unregistered = scope_observation["unowned_paths"]
                                                    if record.get("unregistered_paths") not in (None, unregistered):
                                                        raise ValueError("Author unregistered paths changed during observation")
                                                    projection["unregistered_paths"] = unregistered
                                                    diagnostic = record.get("diagnostic")
                                                    projection["diagnostic"] = {**(diagnostic if isinstance(diagnostic, dict) else {}),
                                                                                "inventory": scope_observation["inventory"]}
                                            def verify():
                                                current = verifier(contract, value, handoff, allow_exhausted=True)
                                                if current != original:
                                                    raise ValueError("Agent failure evidence changed during observation")
                                                return projection
                                        elif record["stage"] in {"review", "implementation"}:
                                            original = verify_bound_host_recovery(contract, value, record,
                                                                                     require_correction=False)
                                            projection = record
                                            def verify():
                                                current = verify_bound_host_recovery(contract, value, record,
                                                                                         require_correction=False)
                                                if current != original:
                                                    raise ValueError("Host recovery evidence changed during observation")
                                                return projection
                                        elif record["stage"] in {"scenario-before", "scenario-after"}:
                                            diagnosis = load("status_diagnosis")
                                            ledger = load("recovery_ledger")
                                            projection, verify = observations.enter_context(
                                                diagnosis.observe_bound_failed_scenario(Path(config["project_root"]), contract,
                                                    value, record, workflow=workflow, journal=journal, runtime=runtime, ledger=ledger))
                                        else:
                                            diagnosis = load("status_diagnosis")
                                            ledger = load("recovery_ledger")
                                            projection, verify = observations.enter_context(
                                                diagnosis.observe_bound_unavailable_check(Path(config["project_root"]), contract,
                                                    value, record, ledger, workflow=workflow, journal=journal, runtime=runtime))
                                        def verify_report():
                                            verify_control_lock(parent, control)
                                            current, _ = journal.read_at(parent, "supervisor-status.json")
                                            current_config, current_hash = journal.read_at(parent, "supervisor-config.json")
                                            if (current != record or current_config != config or current_hash != config_hash
                                                    or journal.exists_at(parent, "supervisor-stop.json")):
                                                raise ValueError("Supervisor evidence changed during observation")
                                            verified = verify()
                                            if (record["stage"] == "preflight" and verified != projection.get("preflight_recovery_path")) or (
                                                    record["stage"] != "preflight" and verified != projection):
                                                raise ValueError("Dependency observation changed before status response")
                                            verify_control_lock(parent, control)
                                            current, _ = journal.read_at(parent, "supervisor-status.json")
                                            current_config, current_hash = journal.read_at(parent, "supervisor-config.json")
                                            if (current != record or current_config != config or current_hash != config_hash
                                                    or journal.exists_at(parent, "supervisor-stop.json")):
                                                raise ValueError("Supervisor evidence changed during observation")
                                        return report(projection, verify_result=verify_report)
                            except (OSError, ValueError, TypeError, KeyError, ImportError, SyntaxError, AttributeError) as error:
                                return report({**observed_operation_requires_reconciliation(record),
                                               "reason": "Saved operation could not be reobserved: " + str(error)})
                            finally:
                                if control is not None:
                                    os.close(control)
                        return report(observed_operation_requires_reconciliation(record))
                    if record and record.get("status") in {"blocked", "stopped", "completed"}:
                        return report(record)
                    if record and record.get("reconciliation_required") is True:
                        return report(record)
                    if record is None:
                        if not journal.exists_at(parent, "supervisor-config.json"):
                            return report({"status": "not-started"})
                        return report(unavailable_controller_status("Saved controller status is missing; operation requires reconciliation"))
                    return report({"status": "interrupted", "last_result": record})
                finally:
                    if guard_lock is not None:
                        os.close(guard_lock)
                    os.close(lock)
            finally:
                os.close(request)
    except TimeoutError as error:
        if str(error) != "Supervisor request lock is busy":
            raise
        return {"status": "uncertain", "reason": "Supervisor control operation is in progress"}
    except FileNotFoundError:
        if opened:
            raise
        try:
            value = workflow.contract(str(contract), inherited_policy=inherited_policy)
            unresolved = orphaned_attribution_status(None, directory, value)
        except (OSError, ValueError, TypeError, KeyError) as error:
            return {"status": "uncertain", "reason": "Controller contract or attribution evidence cannot be inspected: " + str(error),
                    "reconciliation_required": True, "next_action": "inspect-evidence"}
        if unresolved is not None:
            return unresolved
        return {"status": "not-started"}


def legacy_preflight_recovery(project_root, contract_path, repo, reason):
    """Serialize legacy recovery against a first controller start."""
    return _legacy_recovery(project_root, contract_path, repo, None, reason)


def legacy_dependency_recovery(project_root, contract_path, blocker, reason):
    """Retain unbound dependency recovery only before controller evidence exists."""
    if not isinstance(blocker, str) or re.fullmatch(r"recovery-probe-[0-9a-f]{64}", blocker) is None:
        raise ValueError("Recovery requires a recorded blocker identifier")
    return _legacy_recovery(project_root, contract_path, None, blocker, reason)


def _legacy_recovery(project_root, contract_path, repo, blocker, reason):
    project, contract = Path(project_root), Path(contract_path)
    directory = paths(contract)
    names = ("supervisor-config.json", "supervisor-status.json", "supervisor.lock",
             "supervisor-guard.lock", "supervisor-guard-binding.json", "supervisor-stop.json")
    with workflow.state.open_directory(directory, create=True) as parent:
        if any(journal.exists_at(parent, name) for name in names):
            return {"status": "uncertain", "reason": "Original controller selection is required before recovery",
                    "reconciliation_required": True, "next_action": "inspect-evidence"}
        request = acquire_request_lock(parent)
        control = None
        try:
            if any(journal.exists_at(parent, name) for name in names):
                return {"status": "uncertain", "reason": "Original controller selection is required before recovery",
                        "reconciliation_required": True, "next_action": "inspect-evidence"}
            control = lock_file(parent, "supervisor-control.lock")
            try:
                fcntl.flock(control, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"status": "uncertain", "reason": "Controller control is busy",
                        "reconciliation_required": True, "next_action": "observe"}

            def verify_host():
                verify_request_lock(parent, request)
                verify_control_lock(parent, control)
                if (not os.path.samestat(os.stat(directory, follow_symlinks=False), os.fstat(parent))
                        or any(journal.exists_at(parent, name) for name in names)):
                    raise ValueError("Original controller selection is required before recovery")

            try:
                verify_host()
                fcntl.flock(request, fcntl.LOCK_UN)
                @contextmanager
                def host_gate():
                    fcntl.flock(request, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        verify_host()
                        yield
                        verify_host()
                    finally:
                        fcntl.flock(request, fcntl.LOCK_UN)
                if blocker is None:
                    result = schedule.gates.record_preflight_recovery(project, contract, repo, reason,
                                                                       host_verifier=verify_host, host_gate=host_gate)
                else:
                    result = load("recovery_ledger").recover(str(contract), blocker, reason,
                                                               host_verifier=verify_host, host_gate=host_gate)
                verify_host()
                return result
            except (OSError, ValueError, TypeError, KeyError) as error:
                if isinstance(error, ValueError) and str(error) in {"Preflight recovery budget exhausted", "Recovery budget exhausted"}:
                    return {"status": "blocked", "reason": str(error), "next_action": "inspect-evidence"}
                return {"status": "uncertain", "reason": "Recovery publication may exist; " + str(error),
                        "reconciliation_required": True, "recovery_publication_possible": True,
                        "next_action": "inspect-evidence"}
        finally:
            if control is not None:
                os.close(control)
            os.close(request)


def bound_preflight_recovery(project_root, contract_path, repo, reason, *, inherited_policy,
                             expected_contract_sha256, expected_config_sha256):
    """Record or join a preflight correction under the host's retained controller selection."""
    return _bound_recovery(project_root, contract_path, repo, None, reason, inherited_policy=inherited_policy,
                           expected_contract_sha256=expected_contract_sha256,
                           expected_config_sha256=expected_config_sha256)


def bound_dependency_recovery(project_root, contract_path, blocker, reason, *, inherited_policy,
                              expected_contract_sha256, expected_config_sha256):
    """Record or observe one diagnosed dependency correction under the original selection."""
    if not isinstance(blocker, str) or re.fullmatch(r"recovery-probe-[0-9a-f]{64}", blocker) is None:
        raise ValueError("Recovery requires a recorded blocker identifier")
    return _bound_recovery(project_root, contract_path, None, blocker, reason, inherited_policy=inherited_policy,
                           expected_contract_sha256=expected_contract_sha256,
                           expected_config_sha256=expected_config_sha256)


def _bound_recovery(project_root, contract_path, repo, blocker, reason, *, inherited_policy,
                    expected_contract_sha256, expected_config_sha256):
    project, contract = Path(project_root), Path(contract_path)
    policies = runtime.normalize_policy(inherited_policy)
    if (not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json"
            or not isinstance(expected_contract_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", expected_contract_sha256) is None
            or not isinstance(expected_config_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", expected_config_sha256) is None):
        raise ValueError("Bound recovery requires the original controller selection")
    with runtime.state.controller_binding.scope(contract, policies, expected_contract_sha256):
        directory = paths(contract, inherited_policy=policies, expected_sha256=expected_contract_sha256)
        runtime.guard(contract, [project], inherited_policy=policies, expected_sha256=expected_contract_sha256)
        deadline = journal.autonomous_deadline(str(contract))
        if deadline is None:
            raise ValueError("Original controller deadline cannot be verified")
        with workflow.state.open_directory(directory) as parent:
            control = lock_file(parent, "supervisor-control.lock", create=False)
            request = controller = guard = None
            try:
                until = min(time.monotonic() + 55, time.monotonic() + max(0, (deadline - datetime.now(timezone.utc)).total_seconds()))
                controller_contended = False
                while True:
                    try:
                        fcntl.flock(control, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        controller_contended = True
                        if time.monotonic() >= until:
                            return {"status": "uncertain", "reason": "Controller control is busy; observe the existing recovery",
                                    "reconciliation_required": True, "next_action": "observe"}
                        time.sleep(.05)
                request = lock_file(parent, "supervisor-request.lock", create=False)
                try:
                    fcntl.flock(request, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return {"status": "uncertain", "reason": "Controller request is busy; observe the existing operation",
                            "reconciliation_required": True, "next_action": "observe"}
                controller = os.open("supervisor.lock", os.O_RDWR | os.O_NOFOLLOW, dir_fd=parent)
                guard = lock_file(parent, "supervisor-guard.lock", create=False)
                try:
                    fcntl.flock(controller, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return {"status": "uncertain", "reason": "Controller or guard is still active; observe it first",
                            "reconciliation_required": True, "next_action": "observe"}
                config, config_hash = journal.read_at(parent, "supervisor-config.json")
                if (not isinstance(config, dict) or config_hash != expected_config_sha256
                        or config.get("contract_path") != str(contract)
                        or config.get("contract_sha256") != expected_contract_sha256
                        or config.get("project_root") != str(project)):
                    raise ValueError("Supervisor configuration differs from the original selection")
                record, _ = journal.read_at(parent, "supervisor-status.json")
                if not valid_controller_status(record) or record.get("status") in {"running", "stopping", "completed"}:
                    raise ValueError("Supervisor status does not permit recovery")
                if (blocker is None and (record.get("status") != "blocked" or record.get("stage") != "preflight"
                        or record.get("repo") != repo or not isinstance(record.get("phase_id"), str))):
                    raise ValueError("Supervisor status does not name this preflight failure")
                if blocker is not None and (record.get("status") != "blocked" or record.get("blocker") != blocker):
                    raise ValueError("Supervisor status does not name this blocked dependency")
                host_recovery = blocker is not None and record.get("stage") in {"review", "implementation"}
                if host_recovery and record.get("failure") != "pre-intent":
                    raise ValueError("Host recovery requires a confirmed pre-intent retirement")
                if journal.exists_at(parent, "supervisor-stop.json"):
                    return {"status": "blocked", "reason": "Stop request must be reconciled before recovery",
                            "next_action": "inspect-evidence"}
                def verify_host():
                    runtime.guard(contract, [directory, directory / "supervisor-config.json",
                                             directory / "supervisor-status.json", directory / "supervisor-stop.json"], inherited_policy=policies,
                                  expected_sha256=expected_contract_sha256)
                    if not os.path.samestat(os.stat(directory, follow_symlinks=False), os.fstat(parent)):
                        raise ValueError("Supervisor operations directory changed during recovery")
                    verify_request_lock(parent, request)
                    verify_control_lock(parent, control)
                    verify_controller_lock(parent, controller)
                    verify_guard_lock(parent, guard)
                    current, current_hash = journal.read_at(parent, "supervisor-config.json")
                    current_status, _ = journal.read_at(parent, "supervisor-status.json")
                    if (current != config or current_hash != config_hash or current_status != record
                            or journal.exists_at(parent, "supervisor-stop.json")):
                        raise ValueError("Supervisor evidence changed during recovery")
                    if datetime.now(timezone.utc) >= deadline:
                        raise ValueError("Autonomous deadline reached before recovery")
                verify_host()
                # Stop can publish while evidence is being inspected. Acquire the
                # request lock only around a publication or worker admission so
                # the final stop check is ordered with that mutation.
                fcntl.flock(request, fcntl.LOCK_UN)
                @contextmanager
                def host_gate():
                    fcntl.flock(request, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        verify_host()
                        yield
                        verify_host()
                    finally:
                        fcntl.flock(request, fcntl.LOCK_UN)
                if host_recovery:
                    try:
                        value = workflow.contract(str(contract))
                        verify_bound_host_recovery(contract, value, record, require_correction=False)
                        with host_gate():
                            pass
                    except (BlockingIOError, TimeoutError) as error:
                        return {"status": "uncertain", "reason": "Host recovery is being observed: " + str(error),
                                "reconciliation_required": True, "next_action": "observe"}
                    except (OSError, ValueError, TypeError, KeyError) as error:
                        return {"status": "uncertain", "reason": "Host recovery requires reconciliation: " + str(error),
                                "reconciliation_required": True, "next_action": "inspect-evidence"}
                try:
                    if blocker is None:
                        result = schedule.gates.record_preflight_recovery(str(project), str(contract), repo, reason,
                            inherited_policy=policies, expected_contract_sha256=expected_contract_sha256,
                            host_verifier=verify_host, host_gate=host_gate, expected_prior_phase=record["phase_id"])
                    else:
                        binding = runtime.state.controller_binding.current()
                        journal.guard_bound_worker_imports(journal.policy_access(require_cached=True), binding)
                        result = load("recovery_ledger").recover(str(contract), blocker, reason,
                            inherited_policy=policies, expected_contract_sha256=expected_contract_sha256,
                            host_verifier=verify_host, host_gate=host_gate, controller_contended=controller_contended,
                            **({"host_history_verifier": lambda current, entries:
                                verify_recorded_recovery_budget(current, record, entries)} if host_recovery else {}))
                except (OSError, ValueError, TypeError, KeyError) as error:
                    if isinstance(error, ValueError) and str(error) in {"Preflight recovery budget exhausted", "Recovery budget exhausted"}:
                        return {"status": "blocked", "reason": str(error), "next_action": "inspect-evidence"}
                    return {"status": "uncertain", "reason": "Recovery publication may exist; reconciliation required: " + str(error),
                            "reconciliation_required": True, "recovery_publication_possible": True,
                            "next_action": "observe"}
                try:
                    verify_host()
                except (OSError, ValueError, TypeError):
                    return {"status": "uncertain", "reason": "Recovery publication may exist; inspect its recorded evidence",
                            "reconciliation_required": True, "next_action": "observe", "recovery_observation": result}
                return result
            finally:
                for descriptor in (guard, controller, request, control):
                    if descriptor is not None:
                        os.close(descriptor)


def worker(config, lock, *, inherited_policy=()):
    """Hold the inherited controller lock and reconcile steps until stopped."""
    contract = Path(config["contract_path"])
    directory = paths(contract, inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
    with workflow.state.open_directory(directory) as parent:
        lock_stat = os.stat("supervisor.lock", dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(lock_stat.st_mode) or not os.path.samestat(lock_stat, os.fstat(lock)):
            raise ValueError("Supervisor lock binding changed")
        saved, _ = journal.read_at(parent, "supervisor-config.json")
        if saved != config or journal.file_sha256(contract) != config["contract_sha256"]:
            raise ValueError("Supervisor configuration or contract changed")
        previous = None
        author_pending = None
        handoff_pending = None
        reviewer_pending = None
        review_handoff_pending = None
        operation_pending = None
        if journal.exists_at(parent, "supervisor-status.json"):
            previous, _ = journal.read_at(parent, "supervisor-status.json")
            author_pending = author_observation_request(previous)
            handoff_pending = author_handoff_request(previous)
            reviewer_pending = reviewer_observation_request(previous)
            review_handoff_pending = reviewer_handoff_request(previous)
            operation_pending = operation_observation_request(previous)
            if (isinstance(previous, dict) and previous.get("stage") in {"implementation", "review"}
                    and previous.get("observation_only") is True and previous.get("reconciliation_required") is True
                    and author_pending is None and reviewer_pending is None):
                return
            unresolved = journal.unresolved_attribution_status(previous)
            if unresolved is not None:
                previous = unresolved
            elif isinstance(previous, dict) and previous.get("status") == "stopped":
                previous = previous.get("last_result")
            else:
                interrupted = journal.unresolved_attribution_status(previous, include_running=True)
                if interrupted is not None:
                    previous = {**interrupted, "status": "uncertain", "reconciliation_required": True,
                                "next_action": "observe", "reason": "Interrupted attribution requires reconciliation"}
        if review_handoff_pending is not None:
            try:
                with runtime.state.controller_binding.scope(contract, inherited_policy, config["contract_sha256"]):
                    value = workflow.contract(str(contract))
                    deadline = journal.autonomous_deadline(str(contract))
                    if (deadline is None or journal.parse_deadline(review_handoff_pending["deadline_at"]) != deadline
                            or deadline_elapsed(review_handoff_pending["deadline_at"])):
                        raise ValueError("Original autonomous deadline reached or changed")
                    verify_reviewer_handoff(contract, value, review_handoff_pending)
            except (OSError, ValueError, TypeError, KeyError) as error:
                atomic_status(parent, directory, contract, {"status": "uncertain", "last_result": previous,
                    "reason": "Reviewer handoff requires reconciliation: " + str(error),
                    "reconciliation_required": True, "next_action": "inspect-evidence"},
                    inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
                return
        if handoff_pending is not None:
            try:
                with runtime.state.controller_binding.scope(contract, inherited_policy, config["contract_sha256"]):
                    value = workflow.contract(str(contract))
                    deadline = journal.autonomous_deadline(str(contract))
                    if (deadline is None or journal.parse_deadline(handoff_pending["deadline_at"]) != deadline
                            or deadline_elapsed(handoff_pending["deadline_at"])):
                        raise ValueError("Original autonomous deadline reached or changed")
                    verify_author_handoff(contract, value, handoff_pending)
            except (OSError, ValueError, TypeError, KeyError) as error:
                atomic_status(parent, directory, contract, {"status": "uncertain", "last_result": previous,
                    "reason": "Author handoff requires reconciliation: " + str(error),
                    "reconciliation_required": True, "next_action": "inspect-evidence"},
                    inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
                return
        pending = None
        if (isinstance(previous, dict) and previous.get("stage") == "slice-check-attribution"
                and (previous.get("status") in {"running", "uncertain"} or previous.get("observation_only") is True)):
            if (previous.get("status") == "running" and previous.get("reconciliation_required") is not True
                    and previous.get("deadline_at") is not None and not deadline_elapsed(previous["deadline_at"])
                    and attribution_observation_request(previous) is not None):
                pending = {**previous, "observation_only": True}
            else:
                if previous.get("status") == "running":
                    reason = (previous.get("reason", "Attribution requires reconciliation")
                              if previous.get("reconciliation_required") is True else
                              "Original autonomous deadline is unavailable, reached or invalid"
                              if previous.get("deadline_at") is None or deadline_elapsed(previous["deadline_at"])
                              else "Attribution operation identity requires reconciliation")
                    previous = {**previous, "status": "uncertain", "reconciliation_required": True,
                                "reason": reason, "next_action": "observe"}
                    if not isinstance(previous.get("observation"), dict):
                        previous["observation"] = {"status": "unavailable", "possibly_live": True}
                elif previous.get("status") == "uncertain":
                    previous = {**previous, "reconciliation_required": True}
                atomic_status(parent, directory, contract, previous, inherited_policy=inherited_policy,
                              expected_sha256=config["contract_sha256"])
                return
        while True:
            control = lock_file(parent, "supervisor-control.lock")
            try:
                verify_control_lock(parent, control)
                fcntl.flock(control, fcntl.LOCK_EX)
                verify_control_lock(parent, control)
                if journal.exists_at(parent, "supervisor-stop.json"):
                    stopped = {"status": "stopped", "reason": "Stop requested",
                               "at": datetime.now(timezone.utc).isoformat()}
                    if journal.exists_at(parent, "supervisor-status.json"):
                        try:
                            previous, _ = journal.read_at(parent, "supervisor-status.json")
                        except json.JSONDecodeError:
                            previous = None
                        if isinstance(previous, dict):
                            if previous.get("status") == "stopped" and isinstance(previous.get("last_result"), dict):
                                previous = previous["last_result"]
                            if isinstance(previous, dict):
                                stopped["last_result"] = previous
                    atomic_status(parent, directory, contract, stopped, inherited_policy=inherited_policy,
                                  expected_sha256=config["contract_sha256"])
                    return
                try:
                    dispatch_marker = [None]
                    if pending is None and author_pending is None and reviewer_pending is None and operation_pending is None:
                        def before_agent(repo, identifier, deadline_at, *, stage, prefix, label):
                            deadline = journal.autonomous_deadline(str(contract))
                            if (dispatch_marker[0] is not None or not isinstance(repo, str) or not repo
                                    or not isinstance(identifier, str)
                                    or re.fullmatch(re.escape(prefix) + r"[0-9a-f]{64}(?:-retry-[1-9][0-9]*)?", identifier) is None
                                    or deadline is None or journal.parse_deadline(deadline_at) != deadline
                                    or datetime.now(timezone.utc) >= deadline):
                                raise ValueError("Invalid " + label + " dispatch or original deadline")
                            marker = {"status": "uncertain", "stage": stage, "repo": repo,
                                      "phase_id": identifier, "deadline_at": deadline_at, "observation_only": True,
                                      "observation": {"status": "unavailable", "possibly_live": True},
                                      "reconciliation_required": True, "next_action": "observe",
                                      "reason": label.capitalize() + " dispatch was interrupted; evidence requires reconciliation",
                                      "at": datetime.now(timezone.utc).isoformat()}
                            dispatch_marker[0] = marker
                            atomic_status(parent, directory, contract, marker, inherited_policy=inherited_policy,
                                          expected_sha256=config["contract_sha256"])
                            if datetime.now(timezone.utc) >= deadline:
                                raise TimeoutError("Original autonomous deadline reached before " + label + " dispatch")
                        def before_author(repo, identifier, deadline_at):
                            before_agent(repo, identifier, deadline_at, stage="implementation", prefix="auto-implement-", label="author")
                        def before_reviewer(repo, identifier, deadline_at):
                            before_agent(repo, identifier, deadline_at, stage="review", prefix="auto-review-", label="reviewer")
                        def before_attribution(repo, kind, identifier, failed, deadline_at, failed_observation=None,
                                               *, failed_check_budget=None):
                            marker = {"status": "uncertain", "stage": "slice-check-attribution", "repo": repo,
                                      "check_stage": kind, "phase_id": identifier, "failed_phase_id": failed,
                                      "deadline_at": deadline_at, "observation_only": True,
                                      "observation": {"status": "unavailable", "possibly_live": True},
                                      "reconciliation_required": True, "next_action": "observe",
                                      "reason": "Attribution dispatch was interrupted; evidence requires reconciliation",
                                      "at": datetime.now(timezone.utc).isoformat()}
                            if isinstance(failed_observation, dict):
                                marker["failed_check_observation"] = failed_observation
                            if failed_check_budget is not None:
                                if (not isinstance(failed_check_budget, dict)
                                        or set(failed_check_budget) != {"used", "limit", "remaining"}
                                        or any(type(failed_check_budget[key]) is not int for key in failed_check_budget)
                                        or not 0 <= failed_check_budget["used"] <= failed_check_budget["limit"]
                                        or failed_check_budget["remaining"] != failed_check_budget["limit"] - failed_check_budget["used"]):
                                    raise ValueError("Invalid failed-check retry budget")
                                marker["failed_check_budget"] = failed_check_budget
                            if attribution_observation_request(marker) is None or dispatch_marker[0] is not None:
                                raise ValueError("Invalid or repeated attribution dispatch binding")
                            dispatch_marker[0] = marker
                            atomic_status(parent, directory, contract, marker, inherited_policy=inherited_policy,
                                          expected_sha256=config["contract_sha256"])
                        result = schedule.step(config["project_root"], str(contract), config["host"], config["executable"],
                                               inherited_policy=inherited_policy,
                                               expected_contract_sha256=config["contract_sha256"],
                                               attribution_dispatch=before_attribution, author_dispatch=before_author,
                                               reviewer_dispatch=before_reviewer)
                        if dispatch_marker[0] is not None and (
                                not isinstance(result, dict) or result.get("stage") != dispatch_marker[0]["stage"]
                                or result.get("phase_id") != dispatch_marker[0]["phase_id"]
                                or (dispatch_marker[0]["stage"] == "slice-check-attribution"
                                    and result.get("failed_phase_id") != dispatch_marker[0]["failed_phase_id"])):
                            returned = result if isinstance(result, dict) else {"status": "unavailable"}
                            result = {**dispatch_marker[0], "reason": "Dispatch result requires reconciliation",
                                      "dispatch_observation": returned}
                            observation = returned.get("observation")
                            if isinstance(observation, dict):
                                operation = observation.get("operation") or returned.get("phase_id")
                                dependency = {**observation, "operation": operation}
                                result["dependency_observation"] = dependency
                                result["unresolved_operations"] = [{"operation": operation,
                                                                     "observation": dependency}]
                    elif operation_pending is not None:
                        marker = {**operation_pending, "status": "uncertain", "observation_only": True,
                                  "observation": {"status": "unavailable", "possibly_live": True},
                                  "reconciliation_required": True, "next_action": "observe",
                                  "reason": "Operation observation was interrupted; evidence requires reconciliation"}
                        atomic_status(parent, directory, contract, marker, inherited_policy=inherited_policy,
                                      expected_sha256=config["contract_sha256"])
                        try:
                            with workflow.state.controller_binding.scope(contract, inherited_policy, config["contract_sha256"]):
                                deadline = journal.autonomous_deadline(str(contract))
                                if (deadline is None or journal.parse_deadline(operation_pending["deadline_at"]) != deadline
                                        or deadline_elapsed(operation_pending["deadline_at"])):
                                    raise ValueError("Original autonomous deadline reached or changed")
                                value = workflow.contract(str(contract))
                                observed = observe_recorded_operation(contract, value, operation_pending)
                            result = {key: operation_pending[key] for key in ("stage", "repo", "slice_id", "phase_id", "deadline_at")
                                      if key in operation_pending}
                            result.update(status="running" if observed["status"] in {"running", "finished"} else "uncertain",
                                          observation=observed["observation"], observation_only=observed["status"] != "finished",
                                          reason="Operation confirmed; revalidating lifecycle" if observed["status"] == "finished"
                                                 else "Observing the original operation", next_action="observe")
                            if observed["status"] == "finished":
                                operation_pending = None
                            elif observed["status"] == "uncertain":
                                result["reconciliation_required"] = True
                        except (OSError, ValueError, TypeError, KeyError) as error:
                            result = {**marker, "reason": "Operation observation requires reconciliation: " + str(error)}
                    elif reviewer_pending is not None:
                        marker = {**reviewer_pending, "status": "uncertain", "observation_only": True,
                                  "observation": {"status": "unavailable", "possibly_live": True},
                                  "reconciliation_required": True, "next_action": "observe",
                                  "reason": "Reviewer observation was interrupted; evidence requires reconciliation"}
                        atomic_status(parent, directory, contract, marker, inherited_policy=inherited_policy,
                                      expected_sha256=config["contract_sha256"])
                        try:
                            with runtime.state.controller_binding.scope(contract, inherited_policy, config["contract_sha256"]):
                                deadline = journal.autonomous_deadline(str(contract))
                                if (deadline is None or journal.parse_deadline(reviewer_pending["deadline_at"]) != deadline
                                        or deadline_elapsed(reviewer_pending["deadline_at"])):
                                    raise ValueError("Original autonomous deadline reached or changed")
                                value = workflow.contract(str(contract))
                                events = workflow.history(contract.parent / reviewer_pending["repo"], value)
                                expected = str(contract.parent / "reviews" / reviewer_pending["repo"] /
                                               reviewer_pending["phase_id"] / "review.json")
                                if (events and events[-1][2].get("status") in {"reviewed", "needs-fix"}
                                        and events[-1][2].get("review_path") == expected):
                                    handoff = {"repo": reviewer_pending["repo"],
                                               "review_phase_id": reviewer_pending["phase_id"],
                                               "state_path": str(events[-1][1])}
                                    verify_reviewer_handoff(contract, value, handoff)
                                    observed = {"status": events[-1][2]["status"],
                                                "phase_id": reviewer_pending["phase_id"],
                                                "state_path": handoff["state_path"]}
                                else:
                                    observed = schedule.review.advance(config["project_root"], str(contract),
                                        reviewer_pending["repo"], config["host"], config["executable"], verify_models=False,
                                        observe_phase_id=reviewer_pending["phase_id"])
                            if not isinstance(observed, dict) or observed.get("phase_id") != reviewer_pending["phase_id"]:
                                raise ValueError("Reviewer observation names a different operation")
                            result = {"stage": "review", "repo": reviewer_pending["repo"],
                                      "deadline_at": reviewer_pending["deadline_at"], "observation_only": True, **observed}
                            if observed.get("status") in {"reviewed", "needs-fix", "retry-ready"}:
                                result = {**result, "status": "running", "stage": "review-handoff",
                                          "review_phase_id": reviewer_pending["phase_id"], "observation_only": False,
                                          "reason": "Reviewer handoff confirmed; revalidating lifecycle"}
                                result.pop("phase_id", None)
                                reviewer_pending = None
                            elif observed.get("status") == "uncertain":
                                result = {**result, "reconciliation_required": True, "next_action": "observe"}
                        except Exception as error:
                            result = {**marker, "reason": "Reviewer observation requires reconciliation: " + str(error)}
                    elif author_pending is not None:
                        marker = {**author_pending, "status": "uncertain", "observation_only": True,
                                  "observation": {"status": "unavailable", "possibly_live": True},
                                  "reconciliation_required": True, "next_action": "observe",
                                  "reason": "Author observation was interrupted; evidence requires reconciliation"}
                        atomic_status(parent, directory, contract, marker, inherited_policy=inherited_policy,
                                      expected_sha256=config["contract_sha256"])
                        try:
                            with runtime.state.controller_binding.scope(contract, inherited_policy, config["contract_sha256"]):
                                deadline = journal.autonomous_deadline(str(contract))
                                if (deadline is None or journal.parse_deadline(author_pending["deadline_at"]) != deadline
                                        or deadline_elapsed(author_pending["deadline_at"])):
                                    raise ValueError("Original autonomous deadline reached or changed")
                                value = workflow.contract(str(contract))
                                events = workflow.history(contract.parent / author_pending["repo"], value)
                                if (events and events[-1][2].get("status") == "implemented"
                                        and events[-1][2].get("implementation_phase_id") == author_pending["phase_id"]):
                                    handoff = {"repo": author_pending["repo"], "author_phase_id": author_pending["phase_id"],
                                               "state_path": str(events[-1][1])}
                                    verify_author_handoff(contract, value, handoff)
                                    observed = {"status": "implemented", "phase_id": author_pending["phase_id"],
                                                "state_path": handoff["state_path"]}
                                else:
                                    observed = schedule.implementation.advance(config["project_root"], str(contract),
                                        author_pending["repo"], config["host"], config["executable"], verify_models=False,
                                        observe_phase_id=author_pending["phase_id"])
                            if not isinstance(observed, dict) or observed.get("phase_id") != author_pending["phase_id"]:
                                raise ValueError("Author observation names a different operation")
                            result = {"stage": "implementation", "repo": author_pending["repo"],
                                      "deadline_at": author_pending["deadline_at"], "observation_only": True, **observed}
                            if observed.get("status") in {"implemented", "retry-ready"}:
                                result = {**result, "status": "running", "stage": "implementation-handoff",
                                          "author_phase_id": author_pending["phase_id"], "observation_only": False,
                                          "reason": "Author handoff confirmed; revalidating lifecycle"}
                                result.pop("phase_id", None)
                                author_pending = None
                            elif observed.get("status") == "uncertain":
                                result = {**result, "reconciliation_required": True, "next_action": "observe"}
                        except Exception as error:
                            result = {**marker, "reason": "Author observation requires reconciliation: " + str(error)}
                    else:
                        request = attribution_observation_request(pending)
                        try:
                            marker = {**pending, "status": "uncertain", "observation_only": True,
                                      "reconciliation_required": True, "next_action": "observe",
                                      "reason": "Attribution observation was interrupted; evidence requires reconciliation",
                                      "at": datetime.now(timezone.utc).isoformat()}
                            atomic_status(parent, directory, contract, marker, inherited_policy=inherited_policy,
                                          expected_sha256=config["contract_sha256"])
                            with workflow.state.controller_binding.scope(contract, inherited_policy, config["contract_sha256"]):
                                value = workflow.contract(str(contract), inherited_policy=inherited_policy,
                                                          expected_sha256=config["contract_sha256"])
                                if workflow.read_policy(value):
                                    raise ValueError("Attribution observer imports cannot yet be audited under read_excludes")
                                runtime.guard(contract, [Path(__file__).with_name("slice_failed_check_attribution.py")],
                                              inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
                                attribution = load("slice_failed_check_attribution")
                                observed = attribution.advance(config["project_root"], str(contract), request["repo"],
                                    config["host"], config["executable"], kind=request["kind"], verify_models=False,
                                    observe_phase_id=request["phase_id"], failed_phase_id=request["failed_phase_id"])
                                expected_path = str(contract.parent / request["repo"] / "failed-check-attribution"
                                                    / (request["phase_id"] + ".json"))
                                if (not isinstance(observed, dict)
                                        or observed.get("status") not in {"running", "uncertain", "blocked", "attributed"}
                                        or observed.get("phase_id") != request["phase_id"]
                                        or observed.get("failed_phase_id") != request["failed_phase_id"]
                                        or (observed.get("status") == "attributed" and
                                            (observed.get("attribution_path") != expected_path
                                             or not isinstance(observed.get("attribution_sha256"), str)
                                             or re.fullmatch(r"[0-9a-f]{64}", observed["attribution_sha256"]) is None))):
                                    raise ValueError("Attribution observer returned a different operation or invalid result")
                                if observed["status"] == "attributed":
                                    if workflow.guarded_sha(expected_path, value) != observed["attribution_sha256"]:
                                        raise ValueError("Published attribution changed before controller continuation")
                                    observed = {**observed, "observation": attribution.require_current_attribution(
                                        contract, request["phase_id"])}
                        except Exception as error:
                            observed = {"status": "uncertain", "reason": "Attribution observation requires reconciliation: " + str(error),
                                        "observation": {"status": "unavailable", "possibly_live": True},
                                        "reconciliation_required": True, "next_action": "observe"}
                        observation = observed.get("observation")
                        if (isinstance(observation, dict) and isinstance(observation.get("operation"), str)
                                and observation["operation"] != request["phase_id"]):
                            observed = {**observed, "dependency_observation": observation,
                                        "observation": {"status": "unavailable", "possibly_live": True}}
                            observation = observed["observation"]
                        if ((not isinstance(observation, dict) or observation.get("status") == "unavailable")
                                and isinstance(pending.get("observation"), dict)):
                            observed = {**observed, "previous_observation": pending["observation"]}
                        if observed.get("status") == "uncertain":
                            observed = {**observed, "reconciliation_required": True}
                        result = {**pending, **observed, "observation_only": True}
                        if observed.get("status") == "attributed":
                            result = {**result, "status": "running", "observation_only": False,
                                      "reason": "Attribution confirmed; revalidating lifecycle",
                                      "reconciliation_required": False, "next_action": "observe"}
                            pending = None
                        elif result.get("status") == "running" and result.get("reconciliation_required") is not True:
                            pending = result
                    if result.get("stage") == "slice-check-attribution" and result.get("status") == "uncertain":
                        result = {**result, "reconciliation_required": True,
                                  "next_action": result.get("next_action") or "observe"}
                    if (pending is None and result.get("stage") == "slice-check-attribution"
                            and result.get("status") == "running"
                            and result.get("observation_only") is not False
                            and result.get("reconciliation_required") is not True):
                        if attribution_observation_request(result) is None:
                            result = {**result, "status": "uncertain", "reconciliation_required": True,
                                      "reason": "Attribution operation identity requires reconciliation",
                                      "next_action": "observe"}
                        else:
                            pending = {**result, "observation_only": True}
                            result = pending
                except BlockingIOError as error:
                    result = ({**dispatch_marker[0], "reason": "Dispatch requires reconciliation: " + str(error)}
                              if dispatch_marker[0] is not None else
                              {"status": "uncertain", "reason": str(error), "next_action": "observe"})
                except Exception as error:
                    traceback.print_exc()
                    if dispatch_marker[0] is not None:
                        result = {**dispatch_marker[0], "reason": "Dispatch requires reconciliation: " + str(error)}
                    elif (isinstance(error, FileNotFoundError) and error.filename == config["executable"]
                            and error.strerror == "Selected host executable is missing or not executable"):
                        result = missing_host_blocker(error)
                    else:
                        try:
                            recovery = load("controller_recovery")
                            result = recovery.record(contract, config["contract_sha256"], error,
                                                     workflow=workflow, journal=journal, runtime=runtime,
                                                     inherited_policy=inherited_policy)
                        except Exception as recovery_error:
                            traceback.print_exc()
                            result = {"status": "blocked", "reason": str(error),
                                      "recovery_error": str(recovery_error)}
            finally:
                os.close(control)
            if pending is not None and result.get("deadline_at") is None:
                result = {**result, "status": "uncertain", "reason": "Original autonomous deadline is unavailable",
                          "reconciliation_required": True, "next_action": "observe"}
                if not isinstance(result.get("observation"), dict):
                    result["observation"] = {"status": "unavailable", "possibly_live": True}
                pending = None
            expired = (result.get("stage") == "slice-check-attribution"
                       and deadline_elapsed(result.get("deadline_at")))
            if expired:
                result = {**result, "status": "uncertain",
                          "reason": "Original autonomous deadline reached or invalid; attribution requires reconciliation",
                          "reconciliation_required": True, "next_action": "observe"}
                if not isinstance(result.get("observation"), dict):
                    result["observation"] = {"status": "unavailable", "possibly_live": True}
            record = {key: result[key] for key in ("status", "repo", "slice_id", "stage", "lifecycle_status", "phase_id", "phase_status", "reason", "gate_path",
                                                    "deadline_at", "state_path", "review_path", "assessment_path", "matrix_path", "capsule_path", "applied_path", "certificate_path",
                                                    "evidence_paths", "checks", "gate_results", "repairable_failures", "precheck", "digest", "diagnostic_path", "diagnostic", "descriptor_path", "failure", "observation",
                                                    "technical_retries_used", "technical_retries_limit",
                                                    "scope_reconciliation_retries_used", "scope_reconciliation_retries_limit",
                                                    "preflight_recovery_retries_used", "preflight_recovery_retries_limit",
                                                    "recovery_retries_used", "recovery_retries_used_at_least", "recovery_retries_remaining", "recovery_retries_limit",
                                                    "controller_recovery_path", "controller_retries_used", "controller_retries_limit", "recovery_error",
                                                    "unregistered_paths", "criterion_ids", "pending_requirements",
                                                    "handoff_observations", "handoff_path", "handoff_sha256", "scenario_observation",
                                                    "check_id", "check_stage", "blocker", "dependency_observation", "failed_phase_status", "failed_check_budget",
                                                    "failed_phase_id", "attribution_path", "attribution_sha256", "routing",
                                                    "reservation_path", "authorization_path", "authorization_sha256",
                                                    "preparation_path", "preview_path", "destination_path",
                                                    "indexes_path", "index_candidates", "unresolved_indexes",
                                                    "selection_path", "index_update_paths", "archive_status", "archive_path",
                                                    "publication_path", "reconciliation_required", "next_action",
                                                    "unresolved_operations", "observation_only", "failed_check_observation", "author_phase_id", "review_phase_id",
                                                    "previous_observation", "dispatch_observation")
                      if key in result}
            record["at"] = datetime.now(timezone.utc).isoformat()
            atomic_status(parent, directory, contract, record, inherited_policy=inherited_policy,
                          expected_sha256=config["contract_sha256"])
            if result["status"] in {"blocked", "completed"} or expired or result.get("reconciliation_required") is True:
                return
            if result["status"] in {"running", "uncertain"}:
                time.sleep(2 if pending is not None or author_pending is not None or reviewer_pending is not None or operation_pending is not None else .5)


def start_anchor(config, *, inherited_policy=()):
    contract = Path(config["contract_path"])
    anchor = Path(__file__).resolve().with_name("supervisor_anchor.py")
    runtime.guard(contract, [anchor, Path(sys.executable)], inherited_policy=inherited_policy,
                  expected_sha256=config["contract_sha256"])
    lifetime_read, lifetime_write = os.pipe()
    ready_read, ready_write = os.pipe()
    process = None
    try:
        process = subprocess.Popen([sys.executable, "-I", "-B", str(anchor), "anchor", str(lifetime_read), str(ready_write)],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=None,
                                   pass_fds=(lifetime_read, ready_write))
        os.close(lifetime_read)
        lifetime_read = None
        os.close(ready_write)
        ready_write = None
        ready, _, _ = select.select([ready_read], [], [], 10)
        if not ready or os.read(ready_read, 1) != b"1":
            raise OSError("Supervisor process-group anchor failed to start")
        os.set_blocking(lifetime_write, False)
        return lifetime_write, process
    except BaseException:
        os.close(lifetime_write)
        if process is not None:
            process.kill()
            process.wait()
        raise
    finally:
        for descriptor in (lifetime_read, ready_read, ready_write):
            if descriptor is not None:
                os.close(descriptor)


def start_deadline_guard(config, lock, anchor, anchor_lifetime, *, recovered_exit=None, controller_restart=None, inherited_policy=()):
    """Start a separate observer before executing any controller step."""
    contract = Path(config["contract_path"])
    directory = paths(contract, inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
    deadline = journal.autonomous_deadline(str(contract), inherited_policy=inherited_policy,
                                           expected_contract_sha256=config["contract_sha256"])
    if deadline is None:
        raise ValueError("Detached supervisor requires a bound autonomous deadline")
    if datetime.now(timezone.utc) >= deadline:
        raise ValueError("Autonomous deadline reached")
    if os.getpgrp() != os.getpid():
        raise ValueError("Detached supervisor must own its process group")
    guard = Path(__file__).resolve().with_name("supervisor_guard.py")
    runtime.guard(contract, [guard, Path(sys.executable)], inherited_policy=inherited_policy,
                  expected_sha256=config["contract_sha256"])
    lifetime_read, lifetime_write = os.pipe()
    ready_read, ready_write = os.pipe()
    process = None
    try:
        with workflow.state.open_directory(directory) as parent:
            arguments = {"parent": os.getpid(), "group": os.getpgrp(), "directory_fd": parent, "lock_fd": lock,
                         "lifetime_fd": lifetime_read, "ready_fd": ready_write, "contract": str(contract),
                         "contract_sha256": config["contract_sha256"],
                         "deadline_at": deadline.isoformat(), "started_at": datetime.now(timezone.utc).isoformat(),
                         "anchor": anchor, "anchor_fd": anchor_lifetime}
            if inherited_policy:
                arguments["inherited_policy"] = inherited_policy
            if recovered_exit is not None:
                arguments["recovered_exit"] = recovered_exit
            if controller_restart is not None:
                arguments["controller_restart"] = controller_restart
            process = subprocess.Popen([sys.executable, "-I", "-B", str(guard), "guard"], stdin=subprocess.PIPE,
                                       stdout=subprocess.DEVNULL, stderr=None, start_new_session=True,
                                       pass_fds=(parent, lock, lifetime_read, ready_write, anchor_lifetime))
            process.stdin.write(json.dumps(arguments).encode())
            process.stdin.close()
        os.close(lifetime_read)
        lifetime_read = None
        os.close(ready_write)
        ready_write = None
        wait = max(0, min(60, (deadline - datetime.now(timezone.utc)).total_seconds()))
        ready, _, _ = select.select([ready_read], [], [], wait)
        if not ready or os.read(ready_read, 1) != b"1":
            raise OSError("Supervisor deadline guard failed to start")
        return lifetime_write, process
    except BaseException:
        os.close(lifetime_write)
        if process is not None:
            process.terminate()
            process.wait()
        raise
    finally:
        for descriptor in (lifetime_read, ready_read, ready_write):
            if descriptor is not None:
                os.close(descriptor)


def start_emergency_guard(config, lock, started_at, anchor, anchor_lifetime, *, reason="Supervisor deadline guard recovery failed", inherited_policy=()):
    """Retain the run lock while stopping the controller if the normal guard cannot restart."""
    contract = Path(config["contract_path"])
    directory = paths(contract, inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
    guard = Path(__file__).resolve().with_name("supervisor_emergency_guard.py")
    runtime.guard(contract, [guard, Path(sys.executable)], inherited_policy=inherited_policy,
                  expected_sha256=config["contract_sha256"])
    ready_read, ready_write = os.pipe()
    process = None
    try:
        with workflow.state.open_directory(directory) as parent:
            args = {"parent": os.getpid(), "group": os.getpgrp(), "directory_fd": parent, "lock_fd": lock,
                    "ready_fd": ready_write, "contract": str(contract), "started_at": started_at,
                    "contract_sha256": config["contract_sha256"],
                    "anchor": anchor, "anchor_fd": anchor_lifetime, "reason": reason}
            if inherited_policy:
                args["inherited_policy"] = inherited_policy
            process = subprocess.Popen([sys.executable, "-I", "-B", str(guard), "guard"], stdin=subprocess.PIPE,
                                       stdout=subprocess.DEVNULL, stderr=None, start_new_session=True,
                                       pass_fds=(parent, lock, ready_write, anchor_lifetime))
            process.stdin.write(json.dumps(args).encode())
            process.stdin.close()
        os.close(ready_write)
        ready_write = None
        ready, _, _ = select.select([ready_read], [], [], 10)
        if not ready or os.read(ready_read, 1) != b"1":
            raise OSError("Emergency supervisor guard failed to start")
        return process
    except BaseException:
        if process is not None:
            process.terminate()
            process.wait()
        raise
    finally:
        os.close(ready_read)
        if ready_write is not None:
            os.close(ready_write)


class GuardMonitor:
    """Restart an unexpectedly exited guard within a durable run-wide budget."""

    def __init__(self, config, lock, *, restart=None, inherited_policy=()):
        self.config, self.lock = config, lock
        self.inherited_policy = inherited_policy
        self.mutex = threading.Lock()
        self.closing = False
        self.closing_at = None
        self.forced = False
        self.started_at = datetime.now(timezone.utc).isoformat()
        self.directory = paths(Path(config["contract_path"]), inherited_policy=inherited_policy,
                               expected_sha256=config["contract_sha256"])
        self.deadline = journal.autonomous_deadline(config["contract_path"], inherited_policy=inherited_policy,
                                                    expected_contract_sha256=config["contract_sha256"])
        history = load("supervisor_guard_recovery").inspect(config["contract_path"], config["contract_sha256"],
                    workflow=workflow, journal=journal, runtime=runtime, inherited_policy=inherited_policy)
        if history["attempts"] > history["limit"]:
            raise ValueError("Supervisor deadline guard retries exhausted")
        self.anchor_lifetime, self.anchor = start_anchor(config, inherited_policy=inherited_policy)
        try:
            self.lifetime, self.guard = start_deadline_guard(config, lock, self.anchor.pid, self.anchor_lifetime,
                                                              controller_restart=restart, inherited_policy=inherited_policy)
        except BaseException:
            os.close(self.anchor_lifetime)
            self.anchor.wait()
            raise
        self.thread = threading.Thread(target=self.monitor, daemon=True)
        self.thread.start()

    def monitor(self):
        stop_at = None
        while True:
            try:
                code = self.guard.wait(timeout=.2)
            except subprocess.TimeoutExpired:
                with self.mutex:
                    if self.closing:
                        if self.closing_at is not None and time.monotonic() - self.closing_at >= 2:
                            self.guard.kill()
                        continue
                    try:
                        with workflow.state.open_directory(self.directory) as parent:
                            stopping = journal.exists_at(parent, "supervisor-stop.json")
                    except (OSError, ValueError):
                        stopping = False
                    if stopping and stop_at is None:
                        stop_at = time.monotonic()
                    elif not stopping:
                        stop_at = None
                    expired = self.deadline is not None and datetime.now(timezone.utc) >= self.deadline + timedelta(seconds=2)
                    if expired or stop_at is not None and time.monotonic() - stop_at >= 2:
                        self.guard.kill()
                        self.guard.wait()
                        os.close(self.lifetime)
                        self.lifetime = None
                        self.forced = True
                        reason = "Autonomous deadline reached" if expired else "Stop requested"
                        try:
                            start_emergency_guard(self.config, self.lock, self.started_at, self.anchor.pid,
                                                  self.anchor_lifetime, reason=reason, inherited_policy=self.inherited_policy)
                        except Exception:
                            traceback.print_exc()
                        return
                continue
            with self.mutex:
                if self.closing:
                    return
                os.close(self.lifetime)
                self.lifetime = None
                try:
                    self.lifetime, self.guard = start_deadline_guard(self.config, self.lock, self.anchor.pid,
                                                                      self.anchor_lifetime, recovered_exit=code,
                                                                      inherited_policy=self.inherited_policy)
                except Exception as error:
                    traceback.print_exc()
                    self.forced = True
                    if self.lifetime is not None:
                        try:
                            os.write(self.lifetime, b"E")
                            return
                        except (BrokenPipeError, OSError):
                            self.guard.wait()
                    try:
                        reason = "Autonomous deadline reached" if str(error) == "Autonomous deadline reached" else "Supervisor deadline guard recovery failed"
                        start_emergency_guard(self.config, self.lock, self.started_at, self.anchor.pid, self.anchor_lifetime,
                                              reason=reason, inherited_policy=self.inherited_policy)
                    except Exception:
                        traceback.print_exc()
                    return

    def close(self, completed):
        with self.mutex:
            self.closing = True
            self.closing_at = time.monotonic()
            if self.lifetime is not None and completed and not self.forced:
                try:
                    os.write(self.lifetime, b"D")
                except BrokenPipeError:
                    pass
            if self.lifetime is not None:
                os.close(self.lifetime)
        self.thread.join()
        os.close(self.anchor_lifetime)
        self.anchor.wait()


def reconcile_controller_restart(config, reference, *, inherited_policy=()):
    """Record an observed controller exit before re-entering the scheduler."""
    if not isinstance(reference, dict) or set(reference) != {"path", "sha256"}:
        raise ValueError("Invalid controller restart reference")
    contract = Path(config["contract_path"])
    path = Path(reference["path"])
    if path.parent != paths(contract, inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"]) or not re.fullmatch(r"supervisor-restart-[0-9a-f]{32}\.json", path.name):
        raise ValueError("Controller restart reference is outside its run")
    decision = path.with_name(path.stem + "-decision.json")
    runtime.guard(contract, [decision], inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
    saved, _ = journal.read(decision)
    if (not isinstance(saved, dict) or set(saved) != {"schema_version", "restart_sha256", "result"}
            or saved.get("schema_version") != 1 or saved.get("restart_sha256") != reference["sha256"]
            or not isinstance(saved.get("result"), dict)):
        raise ValueError("Controller restart decision changed")
    result = saved["result"]
    if result.get("status") == "blocked" and result.get("reason") == "Controller restart recovery failed":
        return result
    recovery = load("controller_recovery")
    result = recovery.record_restart(config, reference, os.getpid(), workflow=workflow, journal=journal, runtime=runtime,
                                     inherited_policy=inherited_policy)
    if saved != {"schema_version": 1, "restart_sha256": reference["sha256"], "result": result}:
        raise ValueError("Controller restart decision changed")
    return result


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--worker":
        raise SystemExit("Supervisor worker is internal")
    payload, lock = json.load(sys.stdin), int(sys.argv[2])
    if isinstance(payload, dict) and set(payload) in ({"config", "restart"}, {"config", "inherited_policy"},
                                                       {"config", "restart", "inherited_policy"}):
        config, restart = payload["config"], payload.get("restart")
        inherited_policy = runtime.normalize_policy(payload.get("inherited_policy", ()))
    else:
        config, restart = payload, None
        inherited_policy = ()
    try:
        monitor = GuardMonitor(config, lock, restart=restart, inherited_policy=inherited_policy)
    except Exception as error:
        try:
            contract = Path(config["contract_path"])
            directory = paths(contract, inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
            with workflow.state.open_directory(directory) as parent:
                reason = "Autonomous deadline reached" if str(error) == "Autonomous deadline reached" else "Supervisor deadline guard failed to start: " + str(error)
                blocked = retain_unresolved_attribution(parent, {"status": "blocked", "reason": reason,
                    "at": datetime.now(timezone.utc).isoformat()})
                atomic_status(parent, directory, contract, blocked, inherited_policy=inherited_policy,
                    expected_sha256=config["contract_sha256"])
        except Exception:
            traceback.print_exc()
        raise
    completed = False
    try:
        try:
            result = reconcile_controller_restart(config, restart, inherited_policy=inherited_policy) if restart is not None else None
        except Exception as error:
            traceback.print_exc()
            result = {"status": "blocked", "reason": "Controller restart recovery failed", "recovery_error": str(error)}
        if result is not None:
            contract = Path(config["contract_path"])
            directory = paths(contract, inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
            with workflow.state.open_directory(directory) as parent:
                recorded = retain_unresolved_attribution(parent, {**result, "at": datetime.now(timezone.utc).isoformat()})
                atomic_status(parent, directory, contract, recorded,
                              inherited_policy=inherited_policy, expected_sha256=config["contract_sha256"])
        if result is None or result["status"] != "blocked":
            worker(config, lock, inherited_policy=inherited_policy)
        completed = True
    finally:
        monitor.close(completed)
