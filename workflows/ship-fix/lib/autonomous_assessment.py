"""Advance a supported repository through independent acceptance assessment."""

import fcntl
from functools import lru_cache
import importlib.util
import json
import os
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_assessment_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


review = load("autonomous_review")
assessment = load("agent_assessment")
cross_repo = load("cross_repo_observation")
preintent_retry = load("agent_preintent_retry")
phase, workflow, journal = review.phase, review.workflow, review.journal
runtime = phase.agent_operation.runtime_access


@lru_cache(maxsize=1)
def amendment_modules():
    return (load("autonomous_amendment_probe"), load("autonomous_amendment_evidence"),
            load("autonomous_amendment_execution"))


def scenario_evidence(value, selection_path):
    selection = workflow.guarded_load(selection_path, value)
    entries = selection.get("evidence_paths") if isinstance(selection, dict) else None
    if (not isinstance(entries, dict) or any(not isinstance(key, str) or not isinstance(path, str)
                                               for key, path in entries.items())):
        raise ValueError("Final scenario selection lacks criterion evidence")
    return entries


def prompt_for(project, contract, value, repo, previous, events, identifier, *, scenario_final=None):
    history = [{key: event[key] for key in ("source_manifest", "review_path", "applied_path", "matrix_path",
                                             "pre_review_evidence_paths", "gate_evidence_paths") if event.get(key)}
               for _, _, event in events]
    context = {"CONTRACT_PATH": str(contract), "REPO": repo, "REPO_PATH": value["repo_paths"][repo],
               "RUN_DIR": str(contract.parent), "RUN_METADATA": str(contract.parent / "run.json"),
               "PROTOCOL_PATH": str(project / ".agents/workflows/ship-fix/PROTOCOL.md"),
               "HELPER_PATH": str(project / review.HELPER), "SCOPE_FILES": previous["scope_path"],
               "BASELINE_DIR": previous["baseline_dir"], "SOURCE_MANIFEST": previous["source_manifest"],
               "INITIAL_MANIFEST": previous["initial_manifest"], "MATRIX_PATH": previous["matrix_path"],
               "REVIEW_PATH": previous["review_path"], "GATE_EVIDENCE_PATHS": previous["gate_evidence_paths"],
               "DELIVERABLE_MANIFEST": previous.get("deliverable_manifest_path"),
               "APPROVED_PLAN": value.get("approved_snapshot"), "PLAN_PATH": value.get("plan_path"),
               "PRIOR_ARTIFACTS": history, "READ_EXCLUDES": workflow.repo_read_excludes(value, repo)}
    scenario_instruction = ""
    if scenario_final is not None:
        context["SCENARIO_FINAL_SELECTION"] = scenario_final
        context["SCENARIO_EVIDENCE_PATHS"] = scenario_evidence(value, scenario_final)
        scenario_instruction = ("Inspect the initial and final scenario observations and their retained logs in "
                                "SCENARIO_FINAL_SELECTION; independently assess the same declared scenario.\n")
    amendments = load("agent_assessment_amendments").effective(value, repo, workflow=workflow)
    checker_evidence = []
    if amendments:
        context["EFFECTIVE_FIX_AMENDMENTS"] = amendments
        checker_evidence = load("agent_assessment_amendments").evidence_candidates(
            value, previous, workflow=workflow, contract=contract, repo=repo, state_path=events[-1][1])
    if scenario_final is not None:
        checker_evidence = sorted(set(checker_evidence) | {scenario_final} | set(context["SCENARIO_EVIDENCE_PATHS"].values()))
    if amendments or scenario_final is not None:
        context["CHECKER_EVIDENCE_PATHS"] = checker_evidence
    cross = ""
    if value.get("telemetry_policy", {}).get("cross_repo_checker_binding_required"):
        phase_start = contract.parent / "telemetry" / (identifier + "-start.json")
        context["CROSS_REPO_PHASE_START"] = str(phase_start)
        context["CROSS_REPO_READ_EXCLUDES"] = {dependency: workflow.repo_read_excludes(value, dependency)
                                               for dependency in cross_repo.required(value, repo)}
        cross = ("Read the cross_repo_observation in the bound phase start and inspect every required producer "
                 "source manifest and criterion, respecting each producer's CROSS_REPO_READ_EXCLUDES. "
                 "Cross-repository claims require proof against all bound versions.\n"
                 "CROSS_REPO_CHECKER_PHASE_START=" + str(phase_start) + "\n"
                 + cross_repo.read_policy_marker(value, repo, workflow=workflow) + "\n")
    return ("RESULT_MODE=return\nIndependently assess the approved requirements using the installed plan-checker "
            "role. Inspect the original request, scoped changes, review, gates and evidence; return the assessment "
            "JSON described by the role. Never infer empirical proof from code or a green test count. "
            "For new static observations return {assessment, static_evidence}; each observation contains id, "
            "criterion_id, assertion, sites, environment and data_scope. Reference it as evidence:ID in that "
            "criterion's evidence_paths; sites are exact paths in the captured source. "
            "Read every effective fix amendment in the inputs and independently assess its applicable criteria. "
            "Inspect the supplied checker evidence paths before relying on them. "
            "Report unmet or unverified criteria honestly; do not edit files.\n"
            "Invoke each workflow helper alone from the project root as "
            "python3 -I -B .agents/workflows/ship-fix/scripts/<script>.py ...; no cd, assignments, "
            "substitution, heredoc, pipe, redirection or command chaining.\n"
              "Inputs (JSON):\n" + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n" + cross + scenario_instruction
            + "SHIP_USAGE=" + json.dumps({"run_dir": str(contract.parent), "phase_id": identifier},
                                         ensure_ascii=True, separators=(",", ":")) + "\n")


def advance(project_root, contract_path, repo, host, executable, *, verify_models=True):
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Assessment requires absolute project and contract paths")
    value = workflow.contract(str(contract))
    if (repo not in value["repos"] or value.get("autonomy") is None
            or not value.get("telemetry_policy", {}).get("agent_checker_required")):
        raise ValueError("Autonomous assessment requires an operation-bound checker policy")
    operations = contract.parent / "operations"
    runtime.guard(contract, [project, Path(executable), operations, operations / "assessment-step.lock"])
    with workflow.state.open_directory(operations, create=True) as directory:
        fd = journal.descriptor_paths.open_shared_file("assessment-step.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                       0o600, dir_fd=directory)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return _advance(project, contract, value, repo, host, executable, verify_models)
        finally:
            os.close(fd)


def select_attempt(project, contract, value, repo, previous, state_hash):
    limit = value.get("autonomy", {}).get("technical_retries", 0)
    base = "auto-checker-" + state_hash
    operations = contract.parent / "operations"
    for number in range(limit + 1):
        identifier = base if number == 0 else base + "-retry-" + str(number)
        end_path = contract.parent / "telemetry" / (identifier + "-end.json")
        marker, *_ = preintent_retry.paths(contract, identifier)
        runtime.guard(contract, [end_path, marker])
        if phase.artifact_exists(marker):
            try:
                preintent_retry.validate(contract, value, repo, identifier, state_hash, workflow=workflow,
                                         journal=journal, agent=phase.agent_operation)
            except BlockingIOError:
                return identifier, number, {"status": "running", "phase_id": identifier}
            if number == limit:
                return identifier, number, {"status": "blocked", "phase_id": identifier,
                    "reason": "Checker technical retries exhausted", "technical_retries_used": number,
                    "technical_retries_limit": limit}
            scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
            workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
            continue
        if not phase.artifact_exists(end_path):
            return identifier, number, None
        end, _ = journal.read(end_path)
        if end.get("status") not in {"passed", "failed", "blocked", "interrupted"}:
            raise ValueError("Invalid recorded checker phase status")
        recorded = phase.finish(project, contract, identifier, status=end["status"])
        if recorded.get("status") != "recorded":
            return identifier, number, {"status": "uncertain", "phase_id": identifier}
        observed = recorded["observation"]
        status = observed.get("status")
        failure = status if status in {"process-failed", "invalid-result", "incomplete-result"} else None
        actual = observed.get("agent")
        if status in {"result", "recovered-result"} and isinstance(actual, dict):
            if actual.get("status") == "failed":
                failure = "agent-failed"
            elif end.get("status") == "passed":
                try:
                    assessment.response.decode(actual.get("result"))
                except (ValueError, TypeError, KeyError):
                    failure = "invalid-checker-response"
        if failure is None:
            return identifier, number, None
        if number == limit:
            return identifier, number, {"status": "blocked", "phase_id": identifier,
                "reason": "Checker technical retries exhausted", "failure": failure,
                "technical_retries_used": number, "technical_retries_limit": limit}
        scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
        workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
    raise ValueError("Checker retry selection failed")


def _advance(project, contract, value, repo, host, executable, verify_models):
    events = workflow.history(contract.parent / repo, value)
    if not events or events[-1][2].get("status") != "gates-passed":
        raise ValueError("Assessment requires a current gates-passed state")
    workflow.validate_history(str(contract), repo)
    previous_path, previous = events[-1][1:]
    scenario_final = None
    if (value.get("workflow") == "fix" and value.get("acceptance", {}).get("mode") == "scenario-probe"
            and repo in value["acceptance"]["scenario_probes"]):
        scenario_final = load("autonomous_scenario_operation").validate_final_selection_current(project, contract, value, repo)
    amendments = load("agent_assessment_amendments").effective(value, repo, workflow=workflow)
    if amendments:
        probe, selection, execution = amendment_modules()
        if probe.criteria(value, repo):
            selection_path = selection.location(contract, repo, workflow.guarded_sha(previous_path, value))
            if not workflow.guarded_exists(selection_path, value):
                outcome = execution.advance(
                    project, contract, repo, host, executable, verify_models=verify_models)
                if outcome.get("status") != "ready":
                    return outcome
    phase_fields = {"review_source_policy": "bound"}
    checker_evidence = []
    if amendments:
        checker_evidence = load("agent_assessment_amendments").evidence_candidates(
            value, previous, workflow=workflow, contract=contract, repo=repo, state_path=previous_path)
    if scenario_final is not None:
        checker_evidence = sorted(set(checker_evidence) | {scenario_final} | set(scenario_evidence(value, scenario_final).values()))
    if amendments or scenario_final is not None:
        phase_fields["checker_evidence_paths"] = checker_evidence
    identifier, retry_number, stopped = select_attempt(project, contract, value, repo, previous,
                                                        workflow.guarded_sha(previous_path, value))
    if stopped is not None:
        return stopped
    operations = contract.parent / "operations"
    declaration, task = (operations / (identifier + suffix) for suffix in ("-dispatch.json", "-task.json"))
    end = contract.parent / "telemetry" / (identifier + "-end.json")
    runtime.guard(contract, [declaration, task, end])
    if phase.artifact_exists(declaration):
        recorded, _ = journal.read(declaration)
        prefix = assessment.response.bound_prompt_prefix(value, repo, previous_path, previous)
        prompt = recorded.get("prompt")
        if not isinstance(prompt, str) or not prompt.startswith(prefix):
            raise ValueError("Recorded checker dispatch differs from the current state")
        prompt = prompt[len(prefix):]
        if scenario_final is not None and (json.dumps("SCENARIO_FINAL_SELECTION") + ": "
                                           + json.dumps(scenario_final, ensure_ascii=True)) not in prompt:
            raise ValueError("Recorded checker dispatch differs from the current final scenario")
    else:
        prompt = prompt_for(project, contract, value, repo, previous, events, identifier, scenario_final=scenario_final)
    if not phase.artifact_exists(end):
        if not phase.artifact_exists(task):
            if verify_models:
                review.ensure_models(project, contract, host)
            try:
                worker = phase.start(project, contract, identifier, "checker", repo, host, executable, prompt,
                                     phase_fields=phase_fields)
            except ValueError:
                marker, *_ = preintent_retry.paths(contract, identifier)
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
                    preintent_retry.record(contract, value, repo, identifier, workflow.guarded_sha(previous_path, value),
                                           workflow=workflow, journal=journal, agent=phase.agent_operation)
                    return {"status": "running", "phase_id": identifier}
            if verify_models:
                review.ensure_models(project, contract, host)
            try:
                worker = phase.start(project, contract, identifier, "checker", repo, host, executable, prompt,
                                     phase_fields=phase_fields)
            except ValueError:
                marker, *_ = preintent_retry.paths(contract, identifier)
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
            phase.agent_operation.require_phase_status(observation, "passed")
            outcome = "passed"
        except ValueError:
            outcome = "blocked" if observation["status"] in {"result", "recovered-result", "incomplete-result"} else "failed"
        result = phase.finish(project, contract, identifier, status=outcome)
        if result["status"] != "recorded":
            return {"status": result["status"], "phase_id": identifier}
        return _advance(project, contract, value, repo, host, executable, verify_models)
    boundary, _ = journal.read(end)
    if boundary.get("status") != "passed":
        observed = phase.agent_operation.inspect(operations, identifier, recorded_end=boundary)
        actual = observed.get("agent")
        if observed.get("status") in {"result", "recovered-result"} and isinstance(actual, dict):
            try:
                reply = assessment.response.decode(actual.get("result"))
                if reply.get("status") in {"blocked", "interrupted", "failed"}:
                    return {"status": "blocked", "phase_id": identifier, "phase_status": boundary.get("status"),
                            "reason": reply["reason"], "technical_retries_used": retry_number}
            except ValueError:
                pass
        return {"status": "blocked", "phase_id": identifier, "phase_status": boundary.get("status"),
                "reason": "Checker did not complete", "technical_retries_used": retry_number}
    observed = phase.agent_operation.inspect(operations, identifier, recorded_end=boundary)
    reply = assessment.response.decode(observed["agent"]["result"])
    if reply.get("status") in {"blocked", "interrupted", "failed"}:
        return {"status": "blocked", "phase_id": identifier, "reason": reply["reason"],
                "technical_retries_used": retry_number}
    result = assessment.materialize(str(contract), identifier)
    if result.get("status") == "needs-fix":
        return {"status": "blocked", "phase_id": identifier, "reason": "Checker identified unmet or unverified criteria",
                "assessment_path": result["assessment_path"], "criterion_ids": result["criterion_ids"],
                "technical_retries_used": retry_number}
    request_path = contract.parent / "assessments" / repo / identifier / "transition-request.json"
    request = {"status": "verified", "source_manifest": previous["source_manifest"],
               "assessment_path": result["assessment_path"]}
    runtime.guard(contract, [request_path])
    review.review.publish_once(request_path, request)
    output = contract.parent / repo / ("state-" + str(len(events) + 1) + ".json")
    scenario_bound = (value.get("workflow") == "fix" and value.get("acceptance", {}).get("mode") == "scenario-probe"
                      and repo in value["acceptance"]["scenario_probes"])
    locks = phase.agent_operation.phase_locks(str(contract), value, {"repo": repo, "phase": "checker"}, "plan-checker") if scenario_bound else []
    deadline = journal.autonomous_deadline(str(contract)) if locks else None
    descriptors = journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None)
    try:
        review.helper(project, "transition", "--contract", contract, "--repo", repo, "--file", request_path, "--out", output)
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
    return {"status": "verified", "phase_id": identifier, "state_path": str(output), "technical_retries_used": retry_number,
            "assessment_path": result["assessment_path"]}
