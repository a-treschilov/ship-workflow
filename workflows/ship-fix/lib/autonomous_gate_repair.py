"""Run bounded, journaled repairs of failed checks or assessed plan gaps."""

import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_gate_repair_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


repair = load("autonomous_repair")
gates = load("autonomous_gates")
implementation, review, response = repair.implementation, repair.review, repair.response
workflow, phase, journal, runtime = repair.workflow, repair.phase, repair.journal, repair.runtime


def budget_output(text):
    raw = text.lstrip()
    try:
        value, end = json.JSONDecoder().raw_decode(raw)
    except ValueError as error:
        raise ValueError("Gate repair precheck returned invalid JSON") from error
    if not isinstance(value, dict) or raw[end:].strip() not in {"", "OK: review-budget"}:
        raise ValueError("Gate repair precheck returned unexpected output")
    return value


def gate_author_dispatched(contract, value, repo, previous_path, previous, plan, prior_capsule, identifier):
    """Authenticate the author's durable intent before treating failure evidence as historical."""
    operations = contract.parent / "operations"
    intent_path = operations / (identifier + "-intent.json")
    runtime.guard(contract, [intent_path])
    if not workflow.guarded_exists(intent_path, value):
        return False
    task = phase.agent_operation.load_task(operations, identifier, check_live_role=False)
    declaration_path = operations / (identifier + "-dispatch.json")
    start_path = contract.parent / "telemetry" / (identifier + "-start.json")
    runtime.guard(contract, [declaration_path, start_path])
    declaration, _ = journal.read(declaration_path)
    start, _ = journal.read(start_path)
    intent, _ = journal.read(intent_path)
    phase.agent_operation.validate_dispatch(task, declaration, start)
    prefix = response.bound_gate_prompt(value, repo, previous_path, previous,
        contract.parent / "tasks" / (identifier + ".json"), prior_capsule, plan["failures"])
    if (task.get("role") != "implementer" or not task.get("prompt", "").startswith(prefix)
            or start.get("phase") != "gate-fix" or start.get("repo") != repo
            or start.get("previous_state_sha256") != workflow.guarded_sha(previous_path, value)
            or not isinstance(intent, dict) or intent.get("id") != identifier
            or intent.get("argv") != task.get("argv") or intent.get("cwd") != task.get("cwd")
            or intent.get("locks") != task.get("locks") or intent.get("policy_contract") != str(contract)
            or intent.get("stdin_sha256") != hashlib.sha256(task["prompt"].encode()).hexdigest()):
        raise ValueError("Gate author intent does not bind the checked failure")
    return True


def prepare_plan(project, contract, value, repo, previous_path, previous, path, prior_capsule, matrix_refresh=None):
    runtime.guard(contract, [path])
    state_hash = workflow.guarded_sha(previous_path, value)
    pre_review = previous.get("status") in {"implemented", "edited-unverified"}
    gate_id = ("auto-pre-review-" if pre_review else "auto-gates-") + state_hash
    try:
        attempt = (gates.pre_review_attempt(contract, value, repo, state_hash) if pre_review
                   else gates.gate_attempt(contract, value, repo, state_hash))
    except BlockingIOError:
        return None, {"status": "running", "reason": "Check worker lock is busy"}
    if attempt:
        gate_id += "-retry-" + str(attempt)
    gate_dir = contract.parent / ("pre-review" if pre_review else "gates") / repo / gate_id
    group = "pre_review_checks" if pre_review else "required_gates"
    if not phase.artifact_exists(path):
        kind = "pre-review" if pre_review else "gates"
        result = (gates.advance(project, contract, repo, kind=kind, matrix_refresh=matrix_refresh)
                  if pre_review and matrix_refresh else gates.advance(project, contract, repo, kind=kind))
        if result.get("status") != "blocked" or result.get("phase_status") != "failed":
            return None, result
        checks = result.get("checks" if pre_review else "gate_results")
        if not isinstance(checks, dict):
            raise ValueError("Failed gate phase has no per-check results")
        failed = sorted(key for key, item in checks.items() if isinstance(item, dict) and item.get("status") == "failed")
        if not failed:
            return None, {"status": "blocked", "reason": "Gate phase has no recorded failed check", "gate_results": checks}
        declared = {item["id"] for item in value[group][repo]}
        if not set(failed) <= declared:
            raise ValueError("Gate phase reports an undeclared failure")
        evidence = result.get("evidence_paths")
        if not isinstance(evidence, dict):
            raise ValueError("Failed gate phase has no evidence paths")
        failures = []
        if pre_review and [item.get("id") for item in result.get("repairable_failures", [])] != failed:
            return None, {"status": "blocked", "reason": "Pre-review failures lack complete bound evidence",
                          "checks": checks, "evidence_paths": evidence}
        for check_id in failed:
            failure = workflow.check_paths.artifact(gate_dir, check_id, "-record.json")
            runtime.guard(contract, [failure])
            if evidence.get(check_id) != str(failure):
                raise ValueError("Failed gate evidence path differs from the recorded check")
            workflow.gate_failure_proof(value, repo, str(failure), previous)
            failures.append({"id": check_id, "path": str(failure), "sha256": journal.file_sha256(failure)})
        output = review.helper(project, "review-budget", "--contract", contract, "--repo", repo)
        budget = budget_output(output)
        current = previous.get("current_author_agent_id") or previous.get("original_agent_id")
        if (not isinstance(current, str) or not current.strip() or budget.get("status") != "valid"
                or budget.get("state_sha256") != state_hash or budget.get("source_matches_state") is not True):
            raise ValueError("Gate repair precheck does not bind the reviewed state and author")
        if budget.get("gate_fix_budget", {}).get("remaining_attempts", 0) <= 0:
            return None, {"status": "blocked", "reason": "Gate-fix budget exhausted", "precheck": budget,
                          "gate_results": checks, "evidence_paths": evidence}
        if value.get("author_rotation", "resume") == "capsule":
            if not prior_capsule:
                return None, {"status": "blocked", "reason": "Current author capsule is required",
                              "precheck": budget, "evidence_paths": evidence}
            workflow.check_repair_capsule(str(contract), value, repo, prior_capsule,
                                          workflow.history(contract.parent / repo, value), current,
                                          previous["source_fingerprint"], require_local_manifest=True)
        with workflow.state.open_directory(path.parent, create=True):
            pass
        implementation.publish_once(contract, path, {"schema_version": 1, "state_path": str(previous_path),
            "state_sha256": state_hash, "gate_phase_id": gate_id, "failures": failures, "budget": budget,
            "current_author": current, "prior_capsule": prior_capsule})
    plan, _ = journal.read(path)
    if (not isinstance(plan, dict) or plan.get("schema_version") != 1 or plan.get("state_path") != str(previous_path)
            or plan.get("state_sha256") != state_hash or plan.get("gate_phase_id") != gate_id
            or plan.get("current_author") != (previous.get("current_author_agent_id") or previous.get("original_agent_id"))
            or plan.get("prior_capsule") != prior_capsule or not isinstance(plan.get("budget"), dict)
            or plan["budget"].get("state_sha256") != state_hash or plan["budget"].get("source_matches_state") is not True
            or plan["budget"].get("gate_fix_budget", {}).get("remaining_attempts", 0) <= 0
            or not isinstance(plan.get("failures"), list) or not plan["failures"]):
        raise ValueError("Recorded gate repair precheck differs from the current state")
    declared = {item["id"] for item in value[group][repo]}
    author_id = path.parent.name
    base_author = re.sub(r"-retry-[1-9][0-9]*$", "", author_id)
    match = re.fullmatch(re.escape(base_author) + r"-retry-([1-9][0-9]*)", author_id)
    attempts = int(match.group(1)) if match else 0
    identifiers = [base_author if number == 0 else base_author + "-retry-" + str(number)
                   for number in range(attempts + 1)]
    dispatched = any(gate_author_dispatched(contract, value, repo, previous_path, previous, plan, prior_capsule, item)
                     for item in identifiers)
    seen = []
    for item in plan["failures"]:
        if not isinstance(item, dict) or item.get("id") not in declared or item["id"] in seen:
            raise ValueError("Invalid recorded gate failure")
        failure = workflow.check_paths.artifact(gate_dir, item["id"], "-record.json")
        runtime.guard(contract, [failure])
        if item.get("path") != str(failure) or item.get("sha256") != journal.file_sha256(failure):
            raise ValueError("Recorded gate failure changed")
        (workflow.sealed_gate_failure_proof if dispatched else workflow.gate_failure_proof)(value, repo, str(failure), previous)
        seen.append(item["id"])
    if seen != sorted(seen):
        raise ValueError("Gate failures must be uniquely ordered")
    return plan, None


def prepare_gap_plan(project, contract, value, repo, previous_path, previous, path, prior_capsule, host, executable, verify_models):
    runtime.guard(contract, [path])
    state_hash = workflow.guarded_sha(previous_path, value)
    if not phase.artifact_exists(path):
        checker = load("autonomous_assessment")
        result = checker.advance(project, contract, repo, host, executable, verify_models=verify_models)
        if result.get("status") != "blocked" or not result.get("assessment_path") or not result.get("criterion_ids"):
            return None, result
        gap_path = Path(result["assessment_path"])
        runtime.guard(contract, [gap_path])
        gap, _ = journal.read(gap_path)
        required = {item["id"] for item in workflow.criteria_for(value, repo)}
        allowed = {item["id"] for item in value["criteria"] if repo in item["repos"]}
        ids = checker.assessment.response.gaps(gap, required, allowed)
        if ids != result["criterion_ids"] or not ids:
            raise ValueError("Checker gap does not match the identified criteria")
        final = workflow.event_manifest(value, repo, previous)
        workflow.agent_assessment_proof(value, repo, str(gap_path), gap, final)
        budget = budget_output(review.helper(project, "review-budget", "--contract", contract, "--repo", repo))
        current = previous.get("current_author_agent_id") or previous.get("original_agent_id")
        if (not isinstance(current, str) or not current.strip() or budget.get("status") != "valid"
                or budget.get("state_sha256") != state_hash or budget.get("source_matches_state") is not True):
            raise ValueError("Plan-gap precheck does not bind the current state and author")
        if budget.get("exhausted") is not False or budget.get("remaining_passes", 0) <= 0:
            return None, {"status": "blocked", "reason": "Plan-gap repair budget exhausted", "precheck": budget,
                          "assessment_path": str(gap_path), "criterion_ids": ids}
        if value.get("author_rotation", "resume") == "capsule":
            if not prior_capsule:
                return None, {"status": "blocked", "reason": "Current author capsule is required", "precheck": budget}
            workflow.check_repair_capsule(str(contract), value, repo, prior_capsule,
                                          workflow.history(contract.parent / repo, value), current,
                                          previous["source_fingerprint"], require_local_manifest=True)
        with workflow.state.open_directory(path.parent, create=True):
            pass
        implementation.publish_once(contract, path, {"schema_version": 1, "state_path": str(previous_path),
            "state_sha256": state_hash, "assessment_path": str(gap_path), "assessment_sha256": journal.file_sha256(gap_path),
            "criterion_ids": ids, "budget": budget, "current_author": current, "prior_capsule": prior_capsule})
    plan, _ = journal.read(path)
    if (not isinstance(plan, dict) or plan.get("schema_version") != 1 or plan.get("state_path") != str(previous_path)
            or plan.get("state_sha256") != state_hash or plan.get("prior_capsule") != prior_capsule
            or plan.get("current_author") != (previous.get("current_author_agent_id") or previous.get("original_agent_id"))
            or not isinstance(plan.get("budget"), dict) or plan["budget"].get("state_sha256") != state_hash
            or plan["budget"].get("source_matches_state") is not True or plan["budget"].get("exhausted") is not False
            or plan["budget"].get("remaining_passes", 0) <= 0):
        raise ValueError("Recorded plan-gap precheck differs from the current state")
    gap_path = Path(plan.get("assessment_path", ""))
    if not gap_path.is_absolute():
        raise ValueError("Plan-gap assessment path must be absolute")
    runtime.guard(contract, [gap_path])
    gap, gap_hash = journal.read(gap_path)
    if gap_hash != plan.get("assessment_sha256"):
        raise ValueError("Plan-gap assessment changed")
    checker = load("agent_assessment_result")
    required = {item["id"] for item in workflow.criteria_for(value, repo)}
    allowed = {item["id"] for item in value["criteria"] if repo in item["repos"]}
    ids = checker.gaps(gap, required, allowed)
    if not ids or ids != plan.get("criterion_ids"):
        raise ValueError("Recorded plan-gap criteria differ from the checker assessment")
    workflow.agent_assessment_proof(value, repo, str(gap_path), gap, workflow.event_manifest(value, repo, previous))
    return plan, None


def prompt_for(project, contract, value, repo, previous_path, previous, task_path, identifier, prior_capsule, failures):
    amendments = implementation.response.effective_amendments(value, previous)
    runtime.guard(contract, [Path(item["path"]) for item in amendments])
    context = {"CONTRACT_PATH": str(contract), "REPO": repo, "REPO_PATH": value["repo_paths"][repo],
               "RUN_DIR": str(contract.parent), "TASK_PATH": str(task_path), "GATE_FAILURES": failures,
               "CAPSULE_PATH": prior_capsule, "MATRIX_PATH": previous.get("matrix_path"),
               "DELIVERABLE_MANIFEST": previous.get("deliverable_manifest_path"),
               "PROTOCOL_PATH": str(project / ".agents/workflows/ship-fix/PROTOCOL.md"),
               "EFFECTIVE_AMENDMENTS": amendments, "READ_EXCLUDES": workflow.repo_read_excludes(value, repo)}
    return (response.bound_gate_prompt(value, repo, previous_path, previous, task_path, prior_capsule, failures)
            + "Repair the actual failed gates listed in the inputs using the installed implementer role. "
              "Preserve the approved scope, first-touch baselines and existing work. Do not claim independent "
              "review or final acceptance. Return one JSON object with status done, blocked or interrupted; "
              "for done give an absolute capsule draft path and optionally an updated matrix path. "
              "Use only the task's assigned artifact directories. Report genuine gaps, never invent proof.\n"
              "Invoke every workflow helper alone from the project root as "
              "python3 -I -B .agents/workflows/ship-fix/scripts/<script>.py ...; no cd, assignments, "
              "substitution, heredoc, pipe, redirection or command chaining.\n"
              "Inputs (JSON):\n" + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n"
            + "SHIP_USAGE=" + json.dumps({"run_dir": str(contract.parent), "phase_id": identifier},
                                         ensure_ascii=True, separators=(",", ":")) + "\n")


def gap_prompt_for(project, contract, value, repo, previous_path, previous, task_path, identifier, prior_capsule, plan):
    amendments = implementation.response.effective_amendments(value, previous)
    runtime.guard(contract, [Path(item["path"]) for item in amendments])
    context = {"CONTRACT_PATH": str(contract), "REPO": repo, "REPO_PATH": value["repo_paths"][repo],
               "RUN_DIR": str(contract.parent), "TASK_PATH": str(task_path), "ASSESSMENT_PATH": plan["assessment_path"],
               "CRITERION_IDS": plan["criterion_ids"], "CAPSULE_PATH": prior_capsule,
               "MATRIX_PATH": previous.get("matrix_path"), "PROTOCOL_PATH": str(project / ".agents/workflows/ship-fix/PROTOCOL.md"),
               "EFFECTIVE_CRITERIA": workflow.criteria_for(value, repo),
               "EFFECTIVE_AMENDMENTS": amendments, "READ_EXCLUDES": workflow.repo_read_excludes(value, repo)}
    return (response.bound_gap_prompt(value, repo, previous_path, previous, task_path, prior_capsule,
                                      plan["assessment_path"], plan["criterion_ids"])
            + "Repair the listed unmet or unverified requirements using the installed implementer role. "
              "Preserve the approved scope, first-touch baselines and existing work. Record actual evidence for "
              "the original requirements; do not claim independent review or final acceptance. Return one JSON "
              "object with status done, blocked or interrupted; for done give an absolute capsule draft path "
              "and an updated matrix path whenever the existing matrix omits an effective criterion. "
              "The matrix must cover each effective criterion, including approved fix amendments; mark "
              "unverified entries honestly and do not invent evidence. Use only the task's assigned artifact directories.\n"
              "Invoke every workflow helper alone from the project root as "
              "python3 -I -B .agents/workflows/ship-fix/scripts/<script>.py ...; no cd, assignments, "
              "substitution, heredoc, pipe, redirection or command chaining.\n"
              "Inputs (JSON):\n" + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n"
            + "SHIP_USAGE=" + json.dumps({"run_dir": str(contract.parent), "phase_id": identifier},
                                         ensure_ascii=True, separators=(",", ":")) + "\n")


def handoff_paths(contract, evidence, handoff):
    draft = Path(handoff["capsule"])
    matrix = Path(handoff["matrix"]) if handoff.get("matrix") is not None else None
    if (not draft.is_relative_to(evidence) or ".." in draft.parts
            or (matrix is not None and (matrix.parent != evidence / "matrix" or matrix.suffix != ".json"))):
        raise ValueError("Gate repair handoff paths must remain in the assigned evidence directory")
    paths = [draft, *([matrix] if matrix else [])]
    runtime.guard(contract, paths)
    for path in paths:
        journal.file_sha256(path)
    return draft, matrix


def advance(project_root, contract_path, repo, host, executable, *, verify_models=True, kind="gate-fix", matrix_refresh=None):
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Gate repair requires absolute project and contract paths")
    value = workflow.contract(str(contract))
    if kind not in {"gate-fix", "plan-gap"}:
        raise ValueError("Invalid repair kind")
    policy_flag = "agent_plan_gap_required" if kind == "plan-gap" else "agent_gate_repair_required"
    if (value.get("autonomy") is None or not value.get("telemetry_policy", {}).get(policy_flag)
            or value.get("from_review") or value.get("slice_schedules", {}).get(repo) or repo not in value["repos"]):
        raise ValueError("Gate repair requires an authorized operation-bound unsliced contract")
    operations = contract.parent / "operations"
    runtime.guard(contract, [project, Path(executable), operations, operations / "gate-repair-step.lock"])
    with workflow.state.open_directory(operations, create=True) as directory:
        fd = journal.descriptor_paths.open_shared_file("gate-repair-step.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                       0o600, dir_fd=directory)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return _advance(project, contract, value, repo, host, executable, verify_models, kind, matrix_refresh)
        finally:
            os.close(fd)


def _advance(project, contract, value, repo, host, executable, verify_models, kind="gate-fix", matrix_refresh=None):
    events = workflow.history(contract.parent / repo, value)
    allowed = {"gates-passed"} if kind == "plan-gap" else {"implemented", "edited-unverified", "reviewed", "reviewed-with-findings"}
    if not events or events[-1][2].get("status") not in allowed:
        raise ValueError("Gate repair requires a current implementation or reviewed state")
    workflow.validate_history(str(contract), repo)
    previous_path, previous = events[-1][1:]
    base = ("auto-plan-gap-" if kind == "plan-gap" else "auto-gate-repair-") + workflow.guarded_sha(previous_path, value)
    preintent = load("gate_author_preintent")
    limit = value.get("autonomy", {}).get("technical_retries", 0)
    identifier, retry_number, stopped = load("gate_author_retry").select_attempt(
        project, contract, value, repo, previous_path, previous, kind,
        implementation=implementation, workflow=workflow, phase=phase, journal=journal,
        runtime=runtime, retry=repair.retry)
    if stopped is not None:
        return stopped
    author_dir = contract.parent / repo / "author" / identifier
    plan_path = author_dir / ("plan-gap-plan.json" if kind == "plan-gap" else "gate-repair-plan.json")
    base_plan = contract.parent / repo / "author" / base / plan_path.name
    runtime.guard(contract, [plan_path, base_plan])
    if retry_number and not phase.artifact_exists(plan_path):
        original_plan, _ = journal.read(base_plan)
        with workflow.state.open_directory(plan_path.parent, create=True):
            pass
        implementation.publish_once(contract, plan_path, original_plan)
    prior_capsule = (previous.get("current_capsule_path") or previous.get("repair_capsule_path")
                     or previous.get("implementation_capsule_path")
                     if value.get("author_rotation", "resume") == "capsule" else None)
    if kind == "plan-gap":
        plan, stopped = prepare_gap_plan(project, contract, value, repo, previous_path, previous, plan_path, prior_capsule,
                                         host, executable, verify_models)
    else:
        plan, stopped = prepare_plan(project, contract, value, repo, previous_path, previous, plan_path, prior_capsule,
                                     matrix_refresh=matrix_refresh)
    if stopped is not None:
        return stopped
    task_path, evidence = implementation.prepare_task(project, contract, value, repo, previous, identifier)
    operations = contract.parent / "operations"
    declaration, task = (operations / (identifier + suffix) for suffix in ("-dispatch.json", "-task.json"))
    end = contract.parent / "telemetry" / (identifier + "-end.json")
    runtime.guard(contract, [declaration, task, end])
    if phase.artifact_exists(declaration):
        saved, _ = journal.read(declaration)
        prompt = saved.get("prompt")
        prefix = (response.bound_gap_prompt(value, repo, previous_path, previous, task_path, prior_capsule,
                                           plan["assessment_path"], plan["criterion_ids"]) if kind == "plan-gap" else
                  response.bound_gate_prompt(value, repo, previous_path, previous, task_path, prior_capsule, plan["failures"]))
        if not isinstance(prompt, str) or not prompt.startswith(prefix):
            raise ValueError("Recorded gate repair dispatch does not bind the failed checks")
    else:
        prompt = (gap_prompt_for(project, contract, value, repo, previous_path, previous, task_path, identifier, prior_capsule, plan)
                  if kind == "plan-gap" else prompt_for(project, contract, value, repo, previous_path, previous, task_path,
                                                        identifier, prior_capsule, plan["failures"]))
    if retry_number:
        prior = base if retry_number == 1 else base + "-retry-" + str(retry_number - 1)
        marker, *_ = preintent.paths(contract, repo, prior, kind)
        runtime.guard(contract, [marker])
        decision = contract.parent / repo / "author" / prior / "retry-decision.json"
        retry_path = marker if phase.artifact_exists(marker) else decision
        runtime.guard(contract, [retry_path])
        reference = {"path": str(retry_path), "sha256": workflow.guarded_sha(retry_path, value)}
        binding = repair.retry.reference_marker(reference)
        if not phase.artifact_exists(declaration):
            prompt += "Continue any recorded partial work and preserve its retry boundary.\n" + binding + "\n"
        elif prompt.splitlines().count(binding) != 1:
            raise ValueError("Recorded gate author does not bind its retired predecessor")
    handoff = workflow.repo_handoffs.repair_reference(value, repo, workflow=workflow, journal=journal)
    if handoff is not None:
        marker = workflow.repo_handoffs.reference_marker(handoff)
        if not phase.artifact_exists(declaration):
            prompt += "Preserve the synchronization described in the original producer handoff.\n" + marker + "\n"
        elif prompt.splitlines().count(marker) != 1:
            raise ValueError("Recorded repair dispatch does not bind the producer handoff")
    author = plan["current_author"]
    fields = {"action": kind, "agent_id": author,
              "previous_state_path": str(previous_path), "previous_state_sha256": workflow.guarded_sha(previous_path, value)}
    fields.update({"round": previous.get("latest_review_round", 0)} if kind == "plan-gap"
                  else {"attempt": previous.get("gate_fix_count", 0) + 1})
    phase_name = "review-fix" if kind == "plan-gap" else "gate-fix"
    if prior_capsule:
        fields["capsule_path"] = prior_capsule
    session = None if prior_capsule else author
    if not phase.artifact_exists(end):
        if not phase.artifact_exists(task):
            if verify_models:
                review.ensure_models(project, contract, host)
            if session:
                repair.verify_resume_role(project, contract, previous, host, author)
            try:
                worker = phase.start(project, contract, identifier, phase_name, repo, host, executable, prompt,
                                     session_id=session, phase_fields=fields)
            except ValueError:
                marker, *_ = preintent.paths(contract, repo, identifier, kind)
                if phase.artifact_exists(marker):
                    return {"status": "running", "phase_id": identifier}
                raise
            return {"status": "running", "phase_id": identifier, "worker_pid": worker["worker_pid"]}
        observation = phase.agent_operation.inspect(operations, identifier)
        if observation["status"] == "absent":
            diagnostic = operations / (identifier + "-worker-stderr")
            runtime.guard(contract, [diagnostic])
            if phase.artifact_exists(diagnostic):
                with journal.open_regular(diagnostic) as handle:
                    error = handle.read().decode("utf-8", errors="replace")
                if error:
                    try:
                        preintent.record(contract, value, repo, identifier, previous_path, kind, workflow=workflow,
                                         journal=journal, agent=phase.agent_operation)
                    except (ValueError, OSError) as exc:
                        return {"status": "blocked", "phase_id": identifier,
                                "reason": "Gate author source could not be reconciled: " + str(exc),
                                "diagnostic_path": str(diagnostic)}
                    return {"status": "running", "phase_id": identifier}
            if verify_models:
                review.ensure_models(project, contract, host)
            if session:
                repair.verify_resume_role(project, contract, previous, host, author)
            try:
                worker = phase.start(project, contract, identifier, phase_name, repo, host, executable, prompt,
                                     session_id=session, phase_fields=fields)
            except ValueError:
                marker, *_ = preintent.paths(contract, repo, identifier, kind)
                if phase.artifact_exists(marker):
                    return {"status": "running", "phase_id": identifier}
                raise
            return {"status": "running", "phase_id": identifier, "worker_pid": worker["worker_pid"]}
        if observation["status"] in {"running", "uncertain"}:
            return {"status": ("blocked" if observation.get("binding_status") == "unverified"
                               and observation["status"] == "uncertain" else observation["status"]),
                    "phase_id": identifier,
                    **({"reason": observation["binding_reason"], "observation": observation}
                       if observation.get("binding_status") == "unverified" else {})}
        try:
            implementation.artifact_helper(project, "--task", task_path, "scope-check")
        except ValueError as error:
            phase.finish(project, contract, identifier, status="blocked")
            return {"status": "blocked", "phase_id": identifier, "reason": str(error)}
        try:
            phase.agent_operation.require_phase_status(observation, "passed")
            handoff = response.decode_gate(observation["agent"]["result"])
            if handoff["status"] != "done":
                raise ValueError("Author did not report completed gate repair")
            draft, matrix = handoff_paths(contract, evidence, handoff)
            checkpoint = author_dir / "checkpoint.json"
            runtime.guard(contract, [checkpoint])
            checkpoint_value = response.gate_checkpoint(identifier, observation["agent"]["session_id"],
                draft, task_path, matrix, hash_file=journal.file_sha256)
        except (ValueError, KeyError, TypeError, FileNotFoundError):
            outcome = "blocked"
        else:
            implementation.publish_once(contract, checkpoint, checkpoint_value)
            outcome = "passed"
        recorded = phase.finish(project, contract, identifier, status=outcome,
                                checkpoint_path=str(checkpoint) if outcome == "passed" else None)
        if recorded["status"] != "recorded":
            return {"status": recorded["status"], "phase_id": identifier}
        if repair.retry.observed_failure(recorded["observation"], operations, identifier,
                                         agent_operation=phase.agent_operation) is not None:
            return _advance(project, contract, value, repo, host, executable, verify_models, kind, matrix_refresh)
    boundary, _ = journal.read(end)
    recorded = phase.finish(project, contract, identifier, status=boundary["status"],
                            checkpoint_path=boundary.get("checkpoint_path"))
    observation = recorded["observation"]
    if boundary.get("status") != "passed":
        return {"status": "blocked", "phase_id": identifier, "phase_status": boundary.get("status"),
                "reason": (phase.agent_operation.reported_blocker_reason(observation)
                           or "Repair did not produce a completed handoff"), "observation": observation}
    implementation.artifact_helper(project, "--task", task_path, "scope-check")
    handoff = response.decode_gate(observation["agent"]["result"])
    if handoff["status"] != "done":
        raise ValueError("Passed gate repair phase lacks a completed handoff")
    draft, matrix = handoff_paths(contract, evidence, handoff)
    checkpoint = author_dir / "checkpoint.json"
    runtime.guard(contract, [checkpoint])
    if (boundary.get("checkpoint_path") != str(checkpoint)
            or boundary.get("checkpoint_sha256") != journal.file_sha256(checkpoint)):
        raise ValueError("Gate repair checkpoint changed after phase end")
    saved, _ = journal.read(checkpoint)
    if saved != response.gate_checkpoint(identifier, boundary["agent_id"], draft, task_path, matrix,
                                          hash_file=journal.file_sha256):
        raise ValueError("Gate repair handoff changed after phase end")
    capsule = evidence / "capsules" / (identifier + ".json")
    runtime.guard(contract, [capsule])
    implementation.artifact_helper(project, "--task", task_path, "capsule", draft,
                                   "--agent-id", boundary["agent_id"], "--out", capsule)
    scope = workflow.scope_input(previous["scope_path"], value)
    source_scope = workflow.scope_input(previous["source_scope_path"], value)
    captured = workflow.state.capture(value["repo_paths"][repo], sorted(set(scope) | set(source_scope)),
                                     previous.get("excludes", []), workflow.repo_read_excludes(value, repo),
                                     policies=workflow.read_policy(value))
    manifest, request_path = author_dir / "source.json", author_dir / "transition-request.json"
    runtime.guard(contract, [manifest, request_path])
    implementation.publish_once(contract, manifest, captured)
    request = {"status": "edited-unverified", "action": kind, "source_manifest": str(manifest),
               "repair_phase_id": identifier, "current_capsule_path": str(capsule)}
    if kind == "plan-gap":
        request.update(plan_gap_task_path=str(task_path), plan_gap_capsule_path=str(capsule),
                       plan_gap_plan_path=str(plan_path), plan_gap_matrix_path=str(matrix) if matrix else None,
                       gap_assessment_path=plan["assessment_path"])
    else:
        request.update(gate_failure_path=plan["failures"][0]["path"], gate_repair_task_path=str(task_path),
                       gate_repair_capsule_path=str(capsule), gate_repair_plan_path=str(plan_path),
                       gate_repair_matrix_path=str(matrix) if matrix else None)
    if matrix:
        request["matrix_path"] = str(matrix)
    if prior_capsule:
        request["capsule_handoff"] = {"capsule_path": prior_capsule, "new_agent_id": boundary["agent_id"]}
    implementation.publish_once(contract, request_path, request)
    out = contract.parent / repo / ("state-" + str(len(events) + 1) + ".json")
    review.helper(project, "transition", "--contract", contract, "--repo", repo, "--file", request_path, "--out", out)
    result = {"status": "edited-unverified", "phase_id": identifier, "state_path": str(out), "capsule_path": str(capsule)}
    if kind == "plan-gap":
        result.update(assessment_path=plan["assessment_path"], criterion_ids=plan["criterion_ids"])
    else:
        result["gate_failure_paths"] = [item["path"] for item in plan["failures"]]
    return result
