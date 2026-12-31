"""Prepare a scoped task and prompt for the original failed-check author."""

import importlib.util
import json
from pathlib import Path
import re


def load(name):
    source = Path(__file__).with_name(name + ".py")
    spec = importlib.util.spec_from_file_location("ship_failed_check_dispatch_" + name, source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def prepare(contract_path, repo, slice_id, host, *, attribution):
    """Authenticate the original author and derive the next reserved assignment.

    A ready assignment alone does not publish an author phase or start a worker.
    """
    workflow, agent = attribution.workflow, attribution.phase.agent_operation
    contract = Path(contract_path)
    workflow.require(contract.is_absolute() and contract.name == "contract.json"
                     and host in {"codex", "claude"}, "Invalid failed-check author preparation")
    value = workflow.contract(str(contract))
    workflow.state.relative_path(repo)
    workflow.state.relative_path(slice_id)
    rows = workflow.history(contract.parent / repo / "slices" / slice_id, value)
    workflow.require(rows, "Failed-check original author history is missing")
    original_id = rows[0][2].get("implementation_phase_id")
    workflow.require(isinstance(original_id, str), "Failed-check original author phase is missing")
    agent.operation_journal.validate_identifier(original_id)
    operations = contract.parent / "operations"
    for path in (contract, *(operations / (original_id + suffix) for suffix in
            (".lock", "-task.json", "-role.json", "-dispatch.json", "-intent.json", "-result.json",
             "-process.json", "-process-end.json", "-stdout", "-stderr")),
            *(contract.parent / "telemetry" / (original_id + suffix) for suffix in ("-start.json", "-end.json"))):
        workflow.guard_path(path, value)
    for name in ("slice_failed_check_checkpoint", "slice_failed_check_authorization"):
        workflow.guard_path(Path(__file__).with_name(name + ".py"), value)
    prepared = load("slice_failed_check_checkpoint").publish(contract, repo, slice_id, attribution=attribution)
    checkpoint = prepared["record"]
    if checkpoint["mode"] != "repair":
        return {**prepared, "status": "dependency-recheck"}
    auth = load("slice_failed_check_authorization").verify_historical(
        contract, repo, checkpoint["authorization_path"], checkpoint["authorization_sha256"], attribution=attribution)
    evidence_path = auth["attribution_path"]
    workflow.guard_path(evidence_path, value)
    workflow.require(workflow.guarded_sha(evidence_path, value) == auth["attribution_sha256"],
                     "Failed-check attribution changed before author preparation")
    evidence = workflow.guarded_load(evidence_path, value)
    rows = workflow.history(contract.parent / repo / "slices" / slice_id, value)
    workflow.require(rows and rows[0][2].get("author_agent_id") == checkpoint["author_agent_id"],
                     "Failed-check author differs from the original author")
    workflow.require(rows[0][2].get("implementation_phase_id") == original_id,
                     "Failed-check original author phase changed")
    for path in (contract, operations / (original_id + "-task.json"), operations / (original_id + "-role.json"),
                 contract.parent / "telemetry" / (original_id + "-start.json")):
        workflow.guard_path(path, value)
    saved_task = workflow.guarded_load(operations / (original_id + "-task.json"), value)
    workflow.require(isinstance(saved_task, dict) and saved_task.get("session_id") is None
                     and isinstance(saved_task.get("cwd"), str) and Path(saved_task["cwd"]).is_absolute(),
                     "Failed-check original author task is invalid")
    workflow.guard_path(Path(saved_task["cwd"]), value)
    original = agent.load_task(operations, original_id, check_live_role=False)
    workflow.require(original == saved_task, "Failed-check original author task changed")
    end_path = contract.parent / "telemetry" / (original_id + "-end.json")
    workflow.guard_path(end_path, value)
    end = workflow.guarded_load(end_path, value)
    observed = agent.inspect(operations, original_id, recorded_end=end, read_policy=lambda _: workflow.read_policy(value))
    workflow.require(original.get("role") == "implementer" and original.get("host") == host
                     and end.get("status") == "passed" and end.get("agent_id") == checkpoint["author_agent_id"]
                     and observed.get("status") in {"result", "recovered-result"}
                     and observed.get("agent", {}).get("status") == "completed"
                     and observed["agent"].get("session_id") == checkpoint["author_agent_id"],
                     "Failed-check original author result is unavailable")
    identifier = "auto-slice-failed-check-" + prepared["sha256"]
    task_path = contract.parent / "tasks" / (identifier + ".json")
    task = task_for(contract, value, repo, slice_id, identifier, prepared["path"], prepared["sha256"], auth,
                    workflow=workflow)
    prompt = bound_prompt(value, repo, slice_id, task_path, prepared["path"], prepared["sha256"], checkpoint,
                          auth, evidence, workflow=workflow)
    current = load("slice_failed_check_checkpoint").verify_current(contract, repo, slice_id, prepared["path"],
                                                                    prepared["sha256"], attribution=attribution)
    workflow.require(current == checkpoint, "Failed-check checkpoint changed during author preparation")
    return {**prepared, "status": "ready", "phase_id": identifier, "session_id": checkpoint["author_agent_id"],
            "original_phase_id": original_id, "role_sha256": original["role_sha256"], "task_path": str(task_path),
            "task": task, "prompt": prompt}


def task_for(contract_path, value, repo, slice_id, identifier, checkpoint_path, checkpoint_sha, auth, *, workflow):
    """Keep the original first-touch files and restrict new edits to attributed paths."""
    contract, checkpoint_path = Path(contract_path), Path(checkpoint_path)
    workflow.require(contract.is_absolute() and contract.name == "contract.json" and checkpoint_path.is_absolute()
                     and isinstance(checkpoint_sha, str) and re.fullmatch(r"[0-9a-f]{64}", checkpoint_sha)
                     and isinstance(identifier, str) and re.fullmatch(
                         r"auto-slice-failed-check-" + re.escape(checkpoint_sha) + r"(?:-retry-[1-9][0-9]*)?", identifier),
                     "Invalid failed-check author task identity")
    workflow.state.relative_path(repo)
    workflow.state.relative_path(slice_id)
    workflow.require(workflow.guarded_sha(checkpoint_path, value) == checkpoint_sha, "Failed-check checkpoint changed")
    checkpoint = workflow.guarded_load(checkpoint_path, value)
    workflow.require(isinstance(checkpoint, dict) and checkpoint.get("mode") == "repair"
                     and checkpoint.get("slice_id") == slice_id and isinstance(checkpoint.get("authorization_path"), str)
                     and workflow.guarded_sha(checkpoint["authorization_path"], value) == checkpoint.get("authorization_sha256")
                     and workflow.guarded_load(checkpoint["authorization_path"], value) == auth,
                     "Failed-check task differs from its checkpoint authorization")
    rows = workflow.history(contract.parent / repo / "slices" / slice_id, value)
    workflow.require(rows and isinstance(rows[0][2].get("implementation_task_path"), str),
                     "Failed-check repair has no original author task")
    original_path = rows[0][2]["implementation_task_path"]
    workflow.guard_path(original_path, value)
    workflow.require(rows[0][2].get("artifact_hashes", {}).get(original_path) == workflow.guarded_sha(original_path, value),
                     "Original slice task is not sealed")
    original = workflow.guarded_load(original_path, value)
    schedule, plan = workflow.checked_slice_schedule(value, repo, auth["schedule_path"])
    matches = [item for item in schedule["slices"] if item["id"] == slice_id]
    scope = auth["write_scopes"].get(slice_id)
    names = workflow.source_names(value, repo)
    workflow.require(len(matches) == 1 and plan["schedule_sha256"] == auth["schedule_sha256"]
                     and isinstance(original, dict) and original.get("repo") == repo
                     and original.get("slice_id") == slice_id and original.get("contract") == str(contract)
                     and original.get("write_scope") == matches[0]["write_scope"]
                     and isinstance(scope, list) and scope
                     and all(workflow.in_scope(path, original["write_scope"], names) for path in scope),
                     "Failed-check repair scope differs from the original author task")
    directory = contract.parent / repo / "slices" / slice_id / "failed-check-repair" / identifier
    result = {**original, "write_scope": list(scope), "slice_author_phase_id": identifier, "evidence_dir": str(directory / "evidence"),
              "source_scope": str(directory / "source-scope.json"), "slice_failed_check": True,
              "integration_checkpoint_path": str(checkpoint_path), "integration_checkpoint_sha256": checkpoint_sha}
    for path in (directory, Path(result["evidence_dir"]), Path(result["source_scope"]), checkpoint_path):
        workflow.guard_path(path, value)
    return result


def bound_prompt(value, repo, slice_id, task_path, checkpoint_path, checkpoint_sha, checkpoint, auth, attribution, *, workflow):
    """Bind the author to the observed failure without inventing review findings."""
    workflow.require(checkpoint.get("mode") == "repair" and checkpoint.get("slice_id") == slice_id
                     and slice_id in auth.get("write_scopes", {}) and attribution.get("routing", {}).get("status") == "ready"
                     and workflow.guarded_sha(checkpoint_path, value) == checkpoint_sha
                     and workflow.guarded_load(checkpoint_path, value) == checkpoint
                     and workflow.guarded_sha(checkpoint["authorization_path"], value) == checkpoint["authorization_sha256"]
                     and workflow.guarded_load(checkpoint["authorization_path"], value) == auth
                     and workflow.guarded_sha(auth["attribution_path"], value) == auth["attribution_sha256"]
                     and workflow.guarded_load(auth["attribution_path"], value) == attribution,
                     "Slice is not authorized for this failed-check repair")
    findings = [item for item in attribution["routing"]["findings"] if item.get("owner_slices") == [slice_id]]
    workflow.require(findings and {item["path"] for item in findings} == set(auth["write_scopes"][slice_id]),
                     "Failed-check author assignment differs from the independent observation")
    context = {"repo": repo, "repo_path": value["repo_paths"][repo], "slice_id": slice_id,
               "task_path": str(task_path), "author_agent_id": checkpoint["author_agent_id"],
               "checkpoint": {"path": str(checkpoint_path), "sha256": checkpoint_sha},
               "authorization": {"path": checkpoint["authorization_path"], "sha256": checkpoint["authorization_sha256"]},
               "attribution": {"path": auth["attribution_path"], "sha256": auth["attribution_sha256"]},
               "start_manifest": {"path": checkpoint["start_manifest"], "sha256": checkpoint["start_manifest_sha256"]},
               "write_scope": auth["write_scopes"][slice_id], "failed_phase": auth["failed_phase"], "findings": findings}
    return ("Bound slice failed-check repair inputs (JSON):\n" + json.dumps(context, sort_keys=True, ensure_ascii=True) +
            "\n\nRepair only the attributed paths. Preserve first-touch baselines and unrelated work. "
            "Do not claim independent review, passing checks or final acceptance.\n")


def advance(project_root, contract_path, repo, slice_id, host, executable, *, verify_models=True):
    """Start or rejoin the original author, retrying only confirmed pre-intent failures."""
    implementation = load("autonomous_implementation")
    workflow, phase, journal = implementation.workflow, implementation.phase, implementation.journal
    project, contract = Path(project_root), Path(contract_path)
    value = workflow.contract(str(contract))
    reserved = load("slice_failed_check_reservation").pending(contract, repo)
    workflow.require(project.is_absolute() and contract.is_absolute() and Path(executable).is_absolute()
                     and reserved is not None and slice_id in reserved["authorization"]["write_scopes"],
                     "Failed-check author requires a reserved scoped repair")
    auth = reserved["authorization"]
    checkpoint_path = (contract.parent / repo / "failed-check-checkpoints" / auth["previous_state_sha256"] /
                       (slice_id + ".json"))
    workflow.guard_path(checkpoint_path, value)
    if not workflow.guarded_exists(checkpoint_path, value):
        prepared = prepare(contract, repo, slice_id, host, attribution=load("slice_failed_check_attribution"))
        checkpoint_path, checkpoint_sha, checkpoint = Path(prepared["path"]), prepared["sha256"], prepared["record"]
    else:
        checkpoint_sha = workflow.guarded_sha(checkpoint_path, value)
        checkpoint = load("slice_failed_check_checkpoint").verify_historical(
            contract, repo, slice_id, checkpoint_path, checkpoint_sha, workflow=workflow)
    retry = load("slice_failed_check_retry")
    limit = value.get("autonomy", {}).get("technical_retries")
    workflow.require(type(limit) is int and limit >= 0, "Invalid failed-check technical retry limit")
    retirement = load("slice_plan_gap_preintent")
    operations = contract.parent / "operations"
    base = retry.identifier(checkpoint_sha, 0)
    def has_later_attempt(current):
        if not workflow.guarded_exists(operations, value):
            return False
        for name in workflow.guarded_names(operations, value):
            later = re.match(re.escape(base) + r"-retry-([1-9][0-9]*)(?:-|\.)", name)
            if later and int(later.group(1)) > current:
                return True
        return False
    exhausted = False
    for attempt in range(limit + 1):
        identifier = retry.identifier(checkpoint_sha, attempt)
        marker, *_ = retirement.paths(contract, identifier)
        workflow.guard_path(marker, value)
        if not workflow.guarded_exists(marker, value):
            break
    else:
        exhausted = True
    if has_later_attempt(attempt):
        return {"status": "uncertain", "stage": "slice-check-repair", "repo": repo, "slice_id": slice_id,
                "phase_id": identifier, "next_action": "observe",
                "reason": "A later failed-check attempt requires reconciliation"}
    prior = None
    if attempt or exhausted:
        try:
            prior = retry.validate_prior(contract, value, repo, slice_id, checkpoint_path, checkpoint_sha, checkpoint,
                attempt + (1 if exhausted else 0), workflow=workflow, journal=journal, agent=phase.agent_operation,
                allow_exhausted=exhausted)
        except BlockingIOError:
            return {"status": "running", "phase_id": identifier, "next_action": "observe"}
    if exhausted:
        workflow.require(isinstance(prior, dict) and isinstance(prior.get("sealed_paths"), list)
                         and prior.get("technical_used") == limit and prior.get("technical_remaining") == 0,
                         "Invalid exhausted failed-check retirement evidence")
        return {"status": "blocked", "stage": "slice-check-repair", "repo": repo, "slice_id": slice_id,
                "phase_id": identifier, "reason": "Failed-check technical retry budget exhausted",
                "failure": "pre-intent", "diagnostic_path": str(retirement.paths(contract, identifier)[1]),
                "evidence_paths": {"retirement": str(marker), "supporting": prior["sealed_paths"]},
                "technical_retries_used": limit, "technical_retries_limit": limit,
                "next_action": "inspect-evidence"}
    task_path = contract.parent / "tasks" / (identifier + ".json")
    operation_path = operations / (identifier + "-task.json")
    end_path = contract.parent / "telemetry" / (identifier + "-end.json")
    for path in (task_path, operations, operation_path, end_path):
        workflow.guard_path(path, value)
    if phase.artifact_exists(end_path):
        end = workflow.guarded_load(end_path, value)
        if end.get("status") != "passed":
            return {"status": "blocked", "phase_id": identifier, "reason": "Original slice author did not complete"}
        return load("slice_plan_gap_dispatch").finalize(project, contract, value, repo, slice_id, identifier,
            checkpoint_path, checkpoint_sha, implementation=implementation, failed_check=True)
    if phase.artifact_exists(operation_path):
        observed = phase.agent_operation.inspect(operations, identifier, read_policy=lambda _: workflow.read_policy(value))
        if observed.get("status") == "absent":
            diagnostic = operations / (identifier + "-worker-stderr")
            if workflow.guarded_exists(diagnostic, value):
                with journal.open_regular(diagnostic) as handle:
                    error = handle.read().decode("utf-8", errors="replace")
                if error:
                    try:
                        retirement.record(contract, value, repo, slice_id, identifier, checkpoint_path, checkpoint_sha,
                                          workflow=workflow, journal=journal, agent=phase.agent_operation)
                    except BlockingIOError:
                        return {"status": "running", "phase_id": identifier, "next_action": "observe"}
                    except (ValueError, OSError) as exc:
                        return {"status": "blocked", "phase_id": identifier,
                                "reason": "Failed-check launch could not be reconciled: " + str(exc),
                                "diagnostic_path": str(diagnostic)}
                    return {"status": "running", "phase_id": identifier}
        if observed.get("status") in {"running", "uncertain", "absent"}:
            return {"status": "uncertain" if observed.get("status") == "absent" else observed["status"],
                    "phase_id": identifier, "observation": observed, "next_action": "observe"}
        try:
            phase.agent_operation.require_phase_status(observed, "passed")
            handoff = load("agent_slice_gate_result").decode(observed["agent"]["result"])
            workflow.require(handoff.get("status") == "done", handoff.get("reason", "Original author did not finish"))
            task = workflow.guarded_load(task_path, value)
            implementation.artifact_helper(project, "--task", task_path, "scope-check")
            response = load("agent_slice_gate_result")
            draft, matrix = response.handoff_paths(handoff, task["evidence_dir"])
            handoff_path = Path(task["evidence_dir"]).parent / "checkpoint.json"
            implementation.publish_once(contract, handoff_path, response.checkpoint(
                identifier, checkpoint["author_agent_id"], draft, task_path, matrix, hash_file=journal.file_sha256))
            finished = phase.finish(project, contract, identifier, status="passed", checkpoint_path=str(handoff_path))
            if finished.get("status") != "recorded":
                return {"status": finished.get("status"), "phase_id": identifier, "observation": observed}
        except (ValueError, KeyError, TypeError, OSError) as error:
            return {"status": "blocked", "phase_id": identifier,
                    "reason": phase.agent_operation.reported_blocker_reason(observed) or str(error),
                    "observation": observed}
        return load("slice_plan_gap_dispatch").finalize(project, contract, value, repo, slice_id, identifier,
            checkpoint_path, checkpoint_sha, implementation=implementation, failed_check=True)
    prepared = prepare(contract, repo, slice_id, host, attribution=load("slice_failed_check_attribution"))
    workflow.require(prepared.get("status") == "ready" and prepared["sha256"] == checkpoint_sha,
                     "Failed-check assignment changed before dispatch")
    task = task_for(contract, value, repo, slice_id, identifier, checkpoint_path, checkpoint_sha, auth, workflow=workflow)
    directory = Path(task["evidence_dir"]).parent
    scope_path = Path(task["source_scope"])
    source_scope = sorted(workflow.manifest(value, repo, checkpoint["start_manifest"])["files"])
    with workflow.state.open_directory(directory, create=True):
        pass
    implementation.publish_once(contract, scope_path, source_scope)
    if not phase.artifact_exists(task_path):
        implementation.artifact_helper(project, "init-task", "--contract", contract, "--repo", repo,
            "--touched", task["touched"], "--baseline", task["baseline_dir"], "--evidence-dir", task["evidence_dir"],
            "--out", task_path, "--slice", slice_id, "--schedule", auth["schedule_path"], "--slice-phase-id", identifier,
            "--source-scope", scope_path, "--integration-checkpoint", checkpoint_path)
    workflow.require(workflow.guarded_load(task_path, value) == task, "Failed-check artifact task changed")
    role_path = project / (".codex/agents/implementer.toml" if host == "codex" else ".claude/agents/implementer.md")
    workflow.guard_path(role_path, value)
    workflow.require(workflow.guarded_sha(role_path, value) == prepared["role_sha256"],
                     "Failed-check author role changed")
    if verify_models:
        implementation.review.ensure_models(project, contract, host)
    previous = workflow.guarded_load(checkpoint["previous_state_path"], value)
    fields = {"slice_id": slice_id, "action": "integration-fix", "agent_id": checkpoint["author_agent_id"],
              "round": previous["latest_review_round"], "previous_state_path": checkpoint["previous_state_path"],
              "previous_state_sha256": checkpoint["previous_state_sha256"], "integration_checkpoint_path": str(checkpoint_path),
              "integration_checkpoint_sha256": checkpoint_sha}
    attribution = workflow.guarded_load(auth["attribution_path"], value)
    prompt = (bound_prompt(value, repo, slice_id, task_path, checkpoint_path, checkpoint_sha, checkpoint, auth,
                           attribution, workflow=workflow)
              + "Resume the original slice author. Use the assigned task and first-touch helpers. "
              "Return JSON with status done, blocked or interrupted; for done include an absolute capsule draft path "
              "and optionally an absolute matrix path under the task evidence directory. Invoke each workflow helper "
              "alone from the project root.\n")
    if attempt:
        prior, *_ = retirement.paths(contract, retry.identifier(checkpoint_sha, attempt - 1))
        prompt += load("agent_repair_retry").reference_marker(
            {"path": str(prior), "sha256": workflow.guarded_sha(prior, value)}) + "\n"
    prompt += "SHIP_USAGE=" + json.dumps({"run_dir": str(contract.parent), "phase_id": identifier}, separators=(",", ":")) + "\n"
    worker = phase.start(project, contract, identifier, "review-fix", repo, host, str(executable), prompt,
                         session_id=checkpoint["author_agent_id"], phase_fields=fields)
    return {"status": "running", "phase_id": identifier, "worker_pid": worker["worker_pid"]}
