"""Bind a slice author to a real checker assessment and approved contribution."""

import json
import importlib.util
from datetime import datetime, timezone
from pathlib import Path
import re


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_plan_gap_dispatch_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def task_for(contract_path, value, repo, slice_id, identifier, checkpoint_path, checkpoint_sha, auth, *, workflow):
    """Derive a run-local artifact task without replacing original baselines or touched history."""
    contract = Path(contract_path)
    workflow.require(contract.is_absolute() and contract.name == "contract.json"
                     and Path(checkpoint_path).is_absolute()
                     and isinstance(checkpoint_sha, str) and re.fullmatch(r"[0-9a-f]{64}", checkpoint_sha)
                     and isinstance(identifier, str) and re.fullmatch(
                         r"auto-slice-plan-gap-" + re.escape(checkpoint_sha) + r"(?:-retry-[1-9][0-9]*)?", identifier),
                     "Invalid slice plan-gap task identity")
    workflow.state.relative_path(repo)
    workflow.state.relative_path(slice_id)
    workflow.require(workflow.guarded_sha(checkpoint_path, value) == checkpoint_sha, "Slice plan-gap checkpoint changed")
    history = workflow.history(contract.parent / repo / "slices" / slice_id, value)
    workflow.require(history and isinstance(history[0][2].get("implementation_task_path"), str),
                     "Slice plan-gap has no original artifact task")
    original_path = history[0][2]["implementation_task_path"]
    workflow.guard_path(original_path, value)
    workflow.require(history[0][2].get("artifact_hashes", {}).get(original_path) == workflow.guarded_sha(original_path, value),
                     "Original slice task is not sealed")
    original = workflow.guarded_load(original_path, value)
    workflow.require(isinstance(original, dict) and original.get("repo") == repo and original.get("slice_id") == slice_id
                     and original.get("write_scope") == auth["write_scopes"].get(slice_id)
                     and original.get("contract") == str(contract), "Original slice task differs from the authorized scope")
    directory = contract.parent / repo / "slices" / slice_id / "plan-gap-repair" / identifier
    result = {**original, "slice_author_phase_id": identifier, "evidence_dir": str(directory / "evidence"),
              "source_scope": str(directory / "source-scope.json"),
              "slice_plan_gap": True,
              "integration_checkpoint_path": str(checkpoint_path), "integration_checkpoint_sha256": checkpoint_sha}
    for path in (directory, Path(result["evidence_dir"]), Path(result["source_scope"]), Path(checkpoint_path)):
        workflow.guard_path(path, value)
    return result


def bound_prompt(value, repo, slice_id, task_path, checkpoint_path, checkpoint_sha, checkpoint, auth, assessment, *, workflow):
    """Describe only criteria actually assigned to this author by the approved schedule."""
    workflow.require(checkpoint.get("mode") == "repair" and checkpoint.get("slice_id") == slice_id
                     and slice_id in auth.get("write_scopes", {}), "Slice is not authorized to repair this plan gap")
    schedule, plan = workflow.checked_slice_schedule(value, repo, auth["schedule_path"])
    workflow.require(plan["schedule_sha256"] == auth["schedule_sha256"], "Plan-gap schedule changed")
    matches = [item for item in schedule["slices"] if item.get("id") == slice_id]
    workflow.require(len(matches) == 1 and matches[0].get("write_scope") == auth["write_scopes"][slice_id],
                     "Plan-gap author scope changed")
    assigned = sorted(key for key, owners in auth["criterion_slices"].items() if slice_id in owners)
    workflow.require(assigned, "Plan-gap author has no assigned criteria")
    rows = assessment.get("criteria") if isinstance(assessment, dict) else None
    workflow.require(isinstance(rows, list) and all(isinstance(item, dict) for item in rows),
                     "Invalid plan-gap assessment")
    mapped = {item.get("criterion_id"): item for item in rows}
    workflow.require(len(mapped) == len(rows) and set(assigned) <= set(mapped), "Plan-gap assessment criteria changed")
    contributions = [item for item in matches[0]["contributions"] if item.get("criterion_id") in assigned]
    added = {item["id"]: item for record in value.get("_fix_amendments", [])
             for item in record["criteria"] if repo in item["repos"]}
    without_contribution = set(assigned) - {item["criterion_id"] for item in contributions}
    workflow.require(without_contribution <= set(added),
                     "Plan-gap slice contributions changed")
    context = {"repo": repo, "repo_path": value["repo_paths"][repo], "slice_id": slice_id,
               "task_path": str(task_path), "author_agent_id": checkpoint["author_agent_id"],
               "checkpoint": {"path": str(checkpoint_path), "sha256": checkpoint_sha},
               "authorization": {"path": checkpoint["authorization_path"], "sha256": checkpoint["authorization_sha256"]},
               "assessment": {"path": auth["assessment_path"], "sha256": auth["assessment_sha256"]},
               "start_manifest": {"path": checkpoint["start_manifest"], "sha256": checkpoint["start_manifest_sha256"]},
               "write_scope": auth["write_scopes"][slice_id], "criteria": [mapped[key] for key in assigned],
               "contributions": contributions}
    if without_contribution:
        context["approved_additions_without_slice_contribution"] = [added[key] for key in sorted(without_contribution)]
        context["assignment_instruction"] = (
            "These additions have no contribution in the original schedule. Inspect only your authorized "
            "write scope; change it if needed or report why no change is needed. Do not claim independent verification.")
    return "Bound slice plan-gap repair inputs (JSON):\n" + json.dumps(context, sort_keys=True, ensure_ascii=True) + "\n\n"


def finalize(project, contract, value, repo, slice_id, identifier, checkpoint_path, checkpoint_sha, *, implementation,
             failed_check=False):
    """Publish the observed author result as unverified slice work."""
    workflow, phase, journal = implementation.workflow, implementation.phase, implementation.journal
    rows = workflow.history(contract.parent / repo / "slices" / slice_id, value)
    if rows and rows[-1][2].get("repair_phase_id") == identifier and rows[-1][2].get("status") == "edited-unverified":
        workflow.audit_slice_history(str(contract), repo, slice_id, strict=True)
        return {"status": "edited-unverified", "phase_id": identifier, "state_path": str(rows[-1][1])}
    operations = contract.parent / "operations"
    end_path = contract.parent / "telemetry" / (identifier + "-end.json")
    end = workflow.guarded_load(end_path, value)
    workflow.require(end.get("status") == "passed", "Slice plan-gap phase has not passed")
    observed = phase.agent_operation.inspect(operations, identifier, recorded_end=end)
    phase.agent_operation.require_phase_status(observed, "passed")
    response = load("agent_slice_gate_result")
    handoff = response.decode(observed["agent"]["result"])
    workflow.require(handoff.get("status") == "done", "Slice plan-gap handoff is incomplete")
    task_path = contract.parent / "tasks" / (identifier + ".json")
    task = workflow.guarded_load(task_path, value)
    draft, matrix = response.handoff_paths(handoff, task["evidence_dir"])
    directory = Path(task["evidence_dir"]).parent
    handoff_path = directory / "checkpoint.json"
    workflow.require(end.get("checkpoint_path") == str(handoff_path)
                     and end.get("checkpoint_sha256") == workflow.guarded_sha(handoff_path, value)
                     and workflow.guarded_load(handoff_path, value) == response.checkpoint(identifier,
                         end["agent_id"], draft, task_path, matrix, hash_file=journal.file_sha256),
                     "Slice plan-gap handoff changed")
    implementation.artifact_helper(project, "--task", task_path, "scope-check")
    capsule = Path(task["evidence_dir"]) / "capsules" / (identifier + ".json")
    implementation.artifact_helper(project, "--task", task_path, "capsule", draft, "--agent-id", end["agent_id"], "--out", capsule)
    checkpoint = workflow.guarded_load(checkpoint_path, value)
    previous = workflow.guarded_load(checkpoint["previous_state_path"], value)
    touched = workflow.scope_input(task["touched"], value)
    start = workflow.manifest(value, repo, checkpoint["start_manifest"])
    scope = sorted(set(start["files"]) | set(touched))
    captured = workflow.state.capture(value["repo_paths"][repo], scope, previous.get("excludes", []),
                                       workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
    source, request_path = directory / "source.json", directory / "transition-request.json"
    implementation.publish_once(contract, source, captured)
    task_field = "slice_failed_check_task_path" if failed_check else "slice_plan_gap_task_path"
    capsule_field = "slice_failed_check_capsule_path" if failed_check else "slice_plan_gap_capsule_path"
    request = {"status": "edited-unverified", "action": "integration-fix", "source_manifest": str(source),
               "base_manifest": previous["base_manifest"], "touched": touched, "repair_phase_id": identifier,
               "integration_path": str(checkpoint_path), task_field: str(task_path), capsule_field: str(capsule)}
    if matrix is not None:
        request["matrix_path"] = str(matrix)
    implementation.publish_once(contract, request_path, request)
    rows = workflow.history(contract.parent / repo / "slices" / slice_id, value)
    output = contract.parent / repo / "slices" / slice_id / ("state-" + str(len(rows) + 1) + ".json")
    implementation.review.helper(project, "slice-transition", "--contract", contract, "--repo", repo, "--slice", slice_id,
                                 "--schedule", value["slice_schedules"][repo]["path"], "--file", request_path, "--out", output)
    return {"status": "edited-unverified", "phase_id": identifier, "state_path": str(output)}


def advance(project_root, contract_path, repo, slice_id, host, executable, *, verify_models=True):
    """Advance one original-author operation; transition and re-review are separate steps."""
    implementation = load("autonomous_implementation")
    workflow, phase, journal = implementation.workflow, implementation.phase, implementation.journal
    retry, checkpoint_module = load("slice_plan_gap_retry"), load("slice_plan_gap_checkpoint")
    project, contract = Path(project_root), Path(contract_path)
    workflow.require(project.is_absolute() and contract.is_absolute() and contract.name == "contract.json"
                     and Path(executable).is_absolute(), "Invalid slice plan-gap dispatch inputs")
    value = workflow.contract(str(contract))
    reserved = load("slice_plan_gap_reservation").pending(contract, repo, workflow=workflow)
    workflow.require(reserved is not None, "Slice plan-gap has no reserved pass")
    auth = reserved["authorization"]
    workflow.require(slice_id in auth["write_scopes"], "Slice is not assigned to plan-gap repair")
    checkpoint_path = (workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "plan-gap-checkpoints" /
                       auth["previous_state_sha256"] / (slice_id + ".json"))
    if workflow.guarded_exists(checkpoint_path, value):
        checkpoint = workflow.guarded_load(checkpoint_path, value)
        checkpoint_sha = workflow.guarded_sha(checkpoint_path, value)
    else:
        prepared = checkpoint_module.publish(contract, repo, slice_id, workflow=workflow, journal=journal)
        checkpoint_path, checkpoint_sha, checkpoint = Path(prepared["path"]), prepared["sha256"], prepared["record"]
    limits = value["autonomy"]
    technical_limit, scope_limit = limits["technical_retries"], limits.get("scope_reconciliation_retries", 0)
    max_attempt = technical_limit + scope_limit
    chain = None
    for attempt in range(max_attempt + 1):
        identifier = retry.identifier(checkpoint_sha, attempt)
        end_path = contract.parent / "telemetry" / (identifier + "-end.json")
        preintent = load("slice_plan_gap_preintent")
        marker, *_ = preintent.paths(contract, identifier)
        if workflow.guarded_exists(marker, value):
            try:
                preintent.validate(contract, value, repo, slice_id, identifier, checkpoint_path, checkpoint_sha,
                                   workflow=workflow, journal=journal, agent=phase.agent_operation)
            except BlockingIOError:
                return {"status": "running", "phase_id": identifier}
            try:
                chain = retry.validate_chain(contract, value, repo, slice_id, checkpoint_path, checkpoint_sha, checkpoint,
                                             attempt + 1, datetime.now(timezone.utc).isoformat(), workflow=workflow)
            except ValueError as error:
                if "retry category budget exceeded" in str(error):
                    return {"status": "blocked", "phase_id": identifier, "reason": str(error)}
                raise
            continue
        if not workflow.guarded_exists(end_path, value):
            operations = contract.parent / "operations"
            if workflow.guarded_exists(operations, value):
                base = retry.identifier(checkpoint_sha, 0)
                for name in workflow.guarded_names(operations, value):
                    later = re.match(re.escape(base) + r"-retry-([1-9][0-9]*)(?:-|\.)", name)
                    if later and int(later.group(1)) > attempt:
                        raise ValueError("Slice plan-gap retry history has a missing earlier boundary")
            break
        end = workflow.guarded_load(end_path, value)
        if end.get("status") == "passed":
            return finalize(project, contract, value, repo, slice_id, identifier, checkpoint_path, checkpoint_sha,
                            implementation=implementation)
        try:
            chain = retry.validate_chain(contract, value, repo, slice_id, checkpoint_path, checkpoint_sha, checkpoint,
                                         attempt + 1, datetime.now(timezone.utc).isoformat(), workflow=workflow)
        except ValueError as error:
            if "retry category budget exceeded" in str(error):
                return {"status": "blocked", "phase_id": identifier, "reason": str(error)}
            raise
    else:
        return {"status": "blocked", "reason": "Slice plan-gap retry budget exhausted"}
    task_path = contract.parent / "tasks" / (identifier + ".json")
    operations = contract.parent / "operations"
    operation_path = operations / (identifier + "-task.json")
    observed = phase.agent_operation.inspect(operations, identifier) if phase.artifact_exists(operation_path) else None
    if observed and observed["status"] in {"running", "uncertain"}:
        return {"status": observed["status"], "phase_id": identifier}
    if observed and observed["status"] == "absent":
        diagnostic = operations / (identifier + "-worker-stderr")
        if workflow.guarded_exists(diagnostic, value):
            with journal.open_regular(diagnostic) as handle:
                error = handle.read().decode("utf-8", errors="replace")
            if error:
                try:
                    load("slice_plan_gap_preintent").record(contract, value, repo, slice_id, identifier,
                        checkpoint_path, checkpoint_sha, workflow=workflow, journal=journal, agent=phase.agent_operation)
                except (ValueError, OSError) as exc:
                    return {"status": "blocked", "phase_id": identifier,
                            "reason": "Slice plan-gap source could not be reconciled: " + str(exc),
                            "diagnostic_path": str(diagnostic)}
                return {"status": "running", "phase_id": identifier}
    if observed is None or observed["status"] == "absent":
        if attempt:
            checked = checkpoint_module.verify_retry(contract, repo, slice_id, checkpoint_path, checkpoint_sha, attempt,
                                                      datetime.now(timezone.utc).isoformat(), workflow=workflow)
            chain = checked["chain"]
        else:
            checkpoint_module.verify_current(contract, repo, slice_id, checkpoint_path, checkpoint_sha, workflow=workflow)
    task = task_for(contract, value, repo, slice_id, identifier, checkpoint_path, checkpoint_sha, auth, workflow=workflow)
    directory = Path(task["evidence_dir"]).parent
    source_scope = Path(task["source_scope"])
    expected_scope = sorted(workflow.manifest(value, repo, checkpoint["start_manifest"])["files"])
    if not workflow.guarded_exists(source_scope, value):
        with workflow.state.open_directory(directory, create=True):
            pass
        implementation.publish_once(contract, source_scope, expected_scope)
    workflow.require(workflow.guarded_load(source_scope, value) == expected_scope, "Slice plan-gap evidence scope changed")
    if not workflow.guarded_exists(task_path, value):
        implementation.artifact_helper(project, "init-task", "--contract", contract, "--repo", repo,
            "--touched", task["touched"], "--baseline", task["baseline_dir"], "--evidence-dir", task["evidence_dir"],
            "--out", task_path, "--slice", slice_id, "--schedule", auth["schedule_path"], "--slice-phase-id", identifier,
            "--source-scope", source_scope, "--integration-checkpoint", checkpoint_path)
    workflow.require(workflow.guarded_load(task_path, value) == task, "Slice plan-gap artifact task changed")
    assessment = workflow.guarded_load(auth["assessment_path"], value)
    prompt = (bound_prompt(value, repo, slice_id, task_path, checkpoint_path, checkpoint_sha, checkpoint, auth, assessment,
                           workflow=workflow)
              + "Resume the original slice author. Fix only the assigned criteria within the approved scope. "
                "Use the task's first-touch and scope helpers, preserve unrelated work, and do not claim independent review. "
                "Return JSON with status done, blocked or interrupted; for done include an absolute capsule draft path "
                "and optionally an absolute matrix path under the task evidence directory. Invoke each workflow helper "
                "alone from the project root.\n")
    if attempt:
        prior = retry.boundary_path(contract, retry.identifier(checkpoint_sha, attempt - 1), value, workflow=workflow)
        prompt += load("agent_repair_retry").reference_marker({"path": str(prior), "sha256": workflow.guarded_sha(prior, value)}) + "\n"
        names = workflow.source_names(value, repo)
        pending = sorted(names.keys(chain["reconciled"]) - names.keys(chain["recognized"]))
        if pending:
            prompt += ("Inspect each recorded unregistered change and its preserved baseline. Use adopt-edit only for "
                       "work you recognize as necessary and preserve unfamiliar work.\n" + retry.reconciliation_marker(pending) + "\n")
    prompt += "SHIP_USAGE=" + json.dumps({"run_dir": str(contract.parent), "phase_id": identifier}, separators=(",", ":")) + "\n"
    previous = workflow.guarded_load(checkpoint["previous_state_path"], value)
    fields = {"slice_id": slice_id, "action": "integration-fix", "agent_id": checkpoint["author_agent_id"],
              "round": previous["latest_review_round"], "previous_state_path": checkpoint["previous_state_path"],
              "previous_state_sha256": checkpoint["previous_state_sha256"], "integration_checkpoint_path": str(checkpoint_path),
              "integration_checkpoint_sha256": checkpoint_sha}
    if observed is None or observed["status"] == "absent":
        if verify_models:
            implementation.review.ensure_models(project, contract, host)
        try:
            worker = phase.start(project, contract, identifier, "review-fix", repo, host, str(executable), prompt,
                                 session_id=checkpoint["author_agent_id"], phase_fields=fields)
        except ValueError:
            marker, *_ = load("slice_plan_gap_preintent").paths(contract, identifier)
            if workflow.guarded_exists(marker, value):
                return {"status": "running", "phase_id": identifier}
            raise
        return {"status": "running", "phase_id": identifier, "worker_pid": worker["worker_pid"]}
    reconciliation = load("slice_plan_gap_reconciliation")
    scope_output = None
    try:
        scope_output = implementation.artifact_helper(project, "--task", task_path, "scope-check")
    except ValueError:
        pass
    passed = False
    if scope_output is not None:
        try:
            phase.agent_operation.require_phase_status(observed, "passed")
            response = load("agent_slice_gate_result")
            handoff = response.decode(observed["agent"]["result"])
            workflow.require(handoff.get("status") == "done", "Plan-gap author did not finish")
            draft, matrix = response.handoff_paths(handoff, task["evidence_dir"])
            handoff_path = directory / "checkpoint.json"
            implementation.publish_once(contract, handoff_path, response.checkpoint(identifier,
                checkpoint["author_agent_id"], draft, task_path, matrix, hash_file=journal.file_sha256))
            ended = phase.finish(project, contract, identifier, status="passed", checkpoint_path=str(handoff_path))
            if ended.get("status") != "recorded":
                return {"status": ended["status"], "phase_id": identifier}
            passed = True
        except (ValueError, KeyError, TypeError, OSError):
            pass
    if passed:
        return finalize(project, contract, value, repo, slice_id, identifier, checkpoint_path, checkpoint_sha,
                        implementation=implementation)
    partial = None
    report_ref = None
    if scope_output is None:
        report = json.loads(implementation.artifact_helper(project, "--task", task_path, "scope-check", "--reconcile"))
        if report.get("unowned_paths"):
            published = reconciliation.publish_report(contract, repo, slice_id, identifier, report, workflow=workflow, journal=journal)
            report_ref = {"path": published["path"], "sha256": published["sha256"]}
            partial = reconciliation.publish_partial(contract, repo, slice_id, identifier, report_ref, workflow=workflow, journal=journal)
    else:
        partial = reconciliation.publish_registered_partial(contract, repo, slice_id, identifier, scope_output,
                                                              workflow=workflow, journal=journal)
    category = retry.failure_category(observed, operations, identifier, report_ref, task["evidence_dir"])
    ended = phase.finish(project, contract, identifier, status="blocked", checkpoint_path=partial["path"] if partial else None)
    if ended.get("status") != "recorded":
        return {"status": ended["status"], "phase_id": identifier}
    if category is None:
        reason = "Slice plan-gap author did not complete"
        agent = observed.get("agent") if isinstance(observed, dict) else None
        if isinstance(agent, dict):
            try:
                reply = load("agent_slice_gate_result").decode(agent.get("result"))
                if reply.get("status") in {"blocked", "interrupted", "failed"} and isinstance(reply.get("reason"), str):
                    reason = reply["reason"]
            except (ValueError, KeyError, TypeError):
                pass
        return {"status": "blocked", "phase_id": identifier, "reason": reason}
    if category == "technical" and (chain["technical_used"] if chain else 0) >= technical_limit:
        return {"status": "blocked", "phase_id": identifier, "reason": "Slice plan-gap technical retries exhausted"}
    if category == "scope-reconciliation" and (chain["scope_used"] if chain else 0) >= scope_limit:
        return {"status": "blocked", "phase_id": identifier, "reason": "Slice plan-gap scope retries exhausted"}
    return {"status": "running", "phase_id": identifier, "reason": "Retrying observed slice plan-gap work"}
