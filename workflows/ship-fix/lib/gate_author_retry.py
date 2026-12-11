"""Select safely recoverable technical attempts for gate and plan-gap authors."""

import importlib.util
import os
from pathlib import Path
import re


def load(name):
    spec = importlib.util.spec_from_file_location("ship_gate_author_retry_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def select_attempt(project, contract, value, repo, previous_path, previous, kind, *, implementation, workflow, phase, journal, runtime, retry):
    """Seal unfinished technical attempts without consuming a review-fix pass."""
    state_hash = workflow.guarded_sha(previous_path, value)
    base = ("auto-plan-gap-" if kind == "plan-gap" else "auto-gate-repair-") + state_hash
    limit = value.get("autonomy", {}).get("technical_retries", 0)
    operations = contract.parent / "operations"
    for number in range(limit + 1):
        identifier = base if number == 0 else base + "-retry-" + str(number)
        end_path = contract.parent / "telemetry" / (identifier + "-end.json")
        decision_path = contract.parent / repo / "author" / identifier / "retry-decision.json"
        preintent = load("gate_author_preintent")
        marker, *_ = preintent.paths(contract, repo, identifier, kind)
        next_id = base + "-retry-" + str(number + 1)
        next_task = operations / (next_id + "-task.json")
        runtime.guard(contract, [end_path, decision_path, next_task, marker])
        if phase.artifact_exists(marker):
            try:
                preintent.validate(contract, value, repo, identifier, previous_path, kind, workflow=workflow,
                                   journal=journal, agent=phase.agent_operation)
            except BlockingIOError:
                return identifier, number, {"status": "running", "phase_id": identifier}
            if number == limit:
                return identifier, number, {"status": "blocked", "phase_id": identifier,
                    "reason": "Gate author technical retries exhausted", "failure": "pre-intent",
                    "technical_retries_used": number, "technical_retries_limit": limit}
            continue
        if not phase.artifact_exists(end_path):
            if phase.artifact_exists(decision_path):
                raise ValueError("Repair retry decision has no completed attempt")
            if workflow.guarded_exists(operations, value):
                for name in workflow.guarded_names(operations, value):
                    matched = re.match(re.escape(base) + r"-retry-([1-9][0-9]*)(?:-|\.)", name)
                    if matched and int(matched.group(1)) > number:
                        raise ValueError("Repair retry history has a missing earlier boundary")
            return identifier, number, None
        end, _ = journal.read(end_path)
        if end.get("status") not in {"passed", "failed", "blocked", "interrupted"}:
            raise ValueError("Invalid recorded gate author phase status")
        recorded = phase.finish(project, contract, identifier, status=end["status"],
                                checkpoint_path=end.get("checkpoint_path"))
        if recorded.get("status") != "recorded":
            return identifier, number, {"status": "uncertain", "phase_id": identifier}
        failure = retry.observed_failure(recorded["observation"], operations, identifier, agent_operation=phase.agent_operation)
        if failure is None:
            return identifier, number, None
        actual = recorded["observation"].get("agent")
        actual_id = actual.get("session_id") if isinstance(actual, dict) else recorded["observation"].get("session_id")
        previous_author = previous.get("current_author_agent_id") or previous.get("original_agent_id")
        rotation = value.get("author_rotation", "resume") == "capsule"
        if (not isinstance(actual_id, str) or not actual_id or end.get("agent_id") != actual_id
                or (actual_id == previous_author if rotation else actual_id != previous_author)):
            return identifier, number, {"status": "blocked", "phase_id": identifier,
                    "reason": "Cannot safely retry a repair without its observed author identity", "failure": failure}
        task_path = contract.parent / "tasks" / (identifier + ".json")
        runtime.guard(contract, [task_path, Path(value["repo_paths"][repo])])
        decision = None
        if phase.artifact_exists(decision_path):
            decision, _ = journal.read(decision_path)
            if (not isinstance(decision, dict) or decision.get("schema_version") != 1
                    or decision.get("phase_id") != identifier or decision.get("state_path") != str(previous_path)
                    or decision.get("state_sha256") != state_hash or decision.get("failure") != failure
                    or decision.get("phase_end_sha256") != workflow.guarded_sha(end_path, value)
                    or decision.get("task_sha256") != workflow.guarded_sha(task_path, value)
                    or not isinstance(decision.get("scope"), list)
                    or not set(previous.get("scope", [])) <= set(decision["scope"])
                    or not isinstance(decision.get("source_scope"), list)
                    or not set(previous.get("source_scope", [])) <= set(decision["source_scope"])
                    or decision.get("source") != end.get("repair_source", {}).get("manifest")):
                raise ValueError("Recorded gate author retry decision changed")
            if phase.artifact_exists(next_task):
                continue
        locks = journal.repository_locks.paths([value["repo_paths"][repo]], write=True)
        runtime.guard(contract, [item["path"] for item in locks])
        deadline = journal.autonomous_deadline(str(contract))
        descriptors = journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline is not None else None)
        try:
            try:
                implementation.artifact_helper(project, "--task", task_path, "scope-check")
                scope = workflow.scope_input(previous["scope_path"], value)
                source_scope = workflow.scope_input(previous["source_scope_path"], value)
                workflow.require(set(previous.get("scope", [])) <= set(scope)
                                 and set(previous.get("source_scope", [])) <= set(source_scope),
                                 "Gate author removed part of its approved scope")
                captured = workflow.state.capture(value["repo_paths"][repo], sorted(set(scope) | set(source_scope)),
                    previous.get("excludes", []), workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
                observed = end.get("repair_source", {}).get("manifest")
                workflow.require(isinstance(observed, dict), "Gate author has no end source observation")
                workflow.state.match_source(captured, observed, workflow.repo_read_excludes(value, repo))
                baseline = workflow.event_manifest(value, repo, previous)
                workflow.require(captured.get("repo_path") == baseline.get("repo_path") and captured.get("head") == baseline.get("head"),
                                 "Gate author changed its repository or baseline revision")
                if phase.artifact_exists(decision_path):
                    workflow.require(decision is not None, "Gate author retry decision appeared during inspection")
                    workflow.require(scope == decision["scope"] and source_scope == decision["source_scope"],
                                     "Gate author retry scope changed after its decision")
                    workflow.state.match_source(captured, decision["source"], workflow.repo_read_excludes(value, repo))
            except (ValueError, OSError, KeyError) as error:
                return identifier, number, {"status": "blocked", "phase_id": identifier,
                    "reason": "Gate author source or scope cannot be safely resumed: " + str(error), "failure": failure}
            if number == limit:
                return identifier, number, {"status": "blocked", "phase_id": identifier,
                    "reason": "Gate author technical retries exhausted", "failure": failure,
                    "technical_retries_used": number, "technical_retries_limit": limit}
            decision = {"schema_version": 1, "phase_id": identifier, "state_path": str(previous_path),
                        "state_sha256": state_hash, "phase_end_sha256": workflow.guarded_sha(end_path, value),
                        "task_sha256": workflow.guarded_sha(task_path, value), "failure": failure,
                        "scope": scope, "source_scope": source_scope, "source": captured}
            with workflow.state.open_directory(decision_path.parent, create=True):
                pass
            implementation.publish_once(contract, decision_path, decision)
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
    raise ValueError("Gate author retry selection failed")
