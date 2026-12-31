"""Resume the original slice author for one independently reviewed repair."""

import fcntl
import importlib.util
import json
import os
import re
from pathlib import Path
from datetime import datetime, timezone


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_slice_repair_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


implementation = load("autonomous_implementation")
response = load("agent_slice_repair_result")
retry = load("slice_repair_retry")
refresh = load("slice_followup_refresh")
repo_findings = load("slice_repo_repair_findings")
workflow, phase, journal, runtime = (implementation.workflow, implementation.phase,
                                      implementation.journal, implementation.runtime)


def advance(project_root, contract_path, repo, slice_id, host, executable, *, verify_models=True):
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Slice repair requires absolute project and contract paths")
    value = workflow.contract(str(contract))
    if not value.get("autonomy") or not value.get("telemetry_policy", {}).get("agent_slice_implementation_required"):
        raise ValueError("Slice repair requires an autonomous operation-bound contract")
    workflow.selected_slice(value, repo, slice_id, value["slice_schedules"][repo]["path"])
    operations = contract.parent / "operations"
    runtime.guard(contract, [project, Path(executable), operations, operations / "slice-repair-step.lock"])
    with workflow.state.open_directory(operations, create=True) as directory:
        fd = journal.descriptor_paths.open_shared_file("slice-repair-step.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                       0o600, dir_fd=directory)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return _advance(project, contract, value, repo, slice_id, host, executable, verify_models)
        finally:
            os.close(fd)


def _advance(project, contract, value, repo, slice_id, host, executable, verify_models):
    directory = contract.parent / repo / "slices" / slice_id
    events = workflow.history(directory, value)
    if not events or events[-1][2].get("status") != "needs-fix":
        raise ValueError("Slice repair requires a current needs-fix state")
    workflow.audit_slice_history(str(contract), repo, slice_id, strict=True)
    previous_path, previous = events[-1][1:]
    if previous.get("review_fix_count", 0) >= previous.get("review_fix_limit", value["autonomy"]["slice_review_fix_limit"]):
        return {"status": "blocked", "reason": "Slice review-fix budget exhausted"}
    original_phase = events[0][2].get("implementation_phase_id")
    original_task_path = events[0][2].get("implementation_task_path")
    if not isinstance(original_phase, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", original_phase) or not original_task_path:
        raise ValueError("Slice repair lacks its original operation-bound author")
    operations = contract.parent / "operations"
    runtime.guard(contract, [operations, operations / (original_phase + "-task.json"), Path(original_task_path)])
    original_operation = phase.agent_operation.load_task(operations, original_phase, check_live_role=False)
    role_path = project / (".codex/agents/implementer.toml" if host == "codex" else ".claude/agents/implementer.md")
    runtime.guard(contract, [Path(original_task_path), role_path])
    if (original_operation.get("role") != "implementer" or original_operation.get("host") != host
            or original_operation.get("role_sha256") != journal.file_sha256(role_path)):
        raise ValueError("Slice repair role differs from the original author session")
    original_task, _ = journal.read(Path(original_task_path))
    base = retry.base_identifier(previous_path, value, workflow=workflow)
    limit = value["autonomy"]["technical_retries"]
    identifier = base
    attempt = 0
    for attempt in range(limit + 1):
        identifier = base if attempt == 0 else base + "-retry-" + str(attempt)
        end_path = contract.parent / "telemetry" / (identifier + "-end.json")
        preintent = load("slice_repair_preintent")
        marker, *_ = preintent.paths(contract, identifier)
        runtime.guard(contract, [end_path, marker])
        if phase.artifact_exists(marker):
            try:
                retirement_evidence = preintent.validate(contract, value, repo, slice_id, identifier, previous_path,
                                                         workflow=workflow, journal=journal, agent=phase.agent_operation)
            except BlockingIOError:
                return {"status": "running", "phase_id": identifier}
            if attempt == limit:
                return {"status": "blocked", "phase_id": identifier, "reason": "Slice repair technical retries exhausted",
                        "failure": "pre-intent", "diagnostic_path": str(preintent.paths(contract, identifier)[1]),
                        "evidence_paths": {"retirement": str(marker), "supporting": retirement_evidence},
                        "technical_retries_used": attempt, "technical_retries_limit": limit}
            continue
        if not phase.artifact_exists(end_path):
            if workflow.guarded_exists(operations, value):
                for name in workflow.guarded_names(operations, value):
                    later = re.match(re.escape(base) + r"-retry-([1-9][0-9]*)(?:-|\.)", name)
                    if later and int(later.group(1)) > attempt:
                        raise ValueError("Slice repair retry history has a missing earlier boundary")
            break
        end_record, _ = journal.read(end_path)
        if end_record.get("status") == "passed":
            break
        observed = phase.agent_operation.inspect(operations, identifier, recorded_end=end_record)
        failure = retry.observed_failure(observed, operations, identifier, agent_operation=phase.agent_operation)
        if failure is None:
            break
        if attempt == limit:
            return {"status": "blocked", "phase_id": identifier, "reason": "Slice repair technical retries exhausted",
                    "failure": failure, "technical_retries_used": attempt, "technical_retries_limit": limit}
        try:
            start_path = contract.parent / "telemetry" / (identifier + "-start.json")
            runtime.guard(contract, [start_path])
            start_record, _ = journal.read(start_path)
            before, after = start_record["repair_source"]["manifest"], end_record["repair_source"]["manifest"]
            if not workflow.state.same_source(before, after, workflow.repo_read_excludes(value, repo)):
                if end_record.get("agent_id") != previous["author_agent_id"]:
                    raise ValueError("Partial repair author identity was not observed")
                if not end_record.get("checkpoint_path"):
                    raise ValueError("Partial slice repair has no verified checkpoint")
                next_id = base + "-retry-" + str(attempt + 1)
                next_start = contract.parent / "telemetry" / (next_id + "-start.json")
                runtime.guard(contract, [next_start])
                if not phase.artifact_exists(next_start):
                    partial = retry.capture_partial(value, repo, slice_id, previous, start_record, workflow=workflow)
                    if partial != after:
                        raise ValueError("Partial slice repair changed after its recorded boundary")
                recovery_path = directory / "repair" / identifier / "recovery.json"
                runtime.guard(contract, [recovery_path])
                expected_recovery = retry.recovery(value, repo, slice_id, identifier, next_id, previous,
                                                   start_path, start_record, end_path, end_record, workflow=workflow)
                if phase.artifact_exists(recovery_path):
                    saved, _ = journal.read(recovery_path)
                    expected_recovery["at"] = saved.get("at") if isinstance(saved, dict) else None
                implementation.publish_once(contract, recovery_path, expected_recovery)
            retry.validate_chain(contract, value, repo, slice_id, previous_path, previous, attempt + 1,
                                 datetime.now(timezone.utc).isoformat(), workflow=workflow)
        except ValueError as error:
            return {"status": "blocked", "phase_id": identifier, "reason": str(error), "failure": failure}
    author_dir = directory / "repair" / identifier
    task_path, evidence, rounds = contract.parent / "tasks" / (identifier + ".json"), author_dir / "evidence", author_dir / "round"
    end = contract.parent / "telemetry" / (identifier + "-end.json")
    operation = operations / (identifier + "-task.json")
    declaration = operations / (identifier + "-dispatch.json")
    runtime.guard(contract, [task_path, evidence, rounds, end, operation, declaration])
    schedule = value["slice_schedules"][repo]["path"]
    if not phase.artifact_exists(task_path):
        implementation.artifact_helper(project, "init-task", "--contract", contract, "--repo", repo,
            "--touched", original_task["touched"], "--baseline", original_task["baseline_dir"],
            "--evidence-dir", evidence, "--out", task_path, "--slice", slice_id, "--schedule", schedule,
            "--slice-phase-id", identifier, "--findings", previous["review_path"], "--round-dir", rounds)
    expected = {**original_task, "slice_author_phase_id": identifier, "evidence_dir": str(evidence),
                "findings": previous["review_path"], "round_dir": str(rounds)}
    task, _ = journal.read(task_path)
    if task != expected:
        raise ValueError("Prepared slice repair task differs from the reviewed scope")
    refresh_context = None
    refresh_auth = None
    if previous.get("integration_path"):
        reserved = workflow.pending_slice_repo_recovery(str(contract), repo)
        if reserved and any(slice_id in owners for owners in reserved["authorization"]["finding_slices"].values()):
            writers = [item for item in reserved["authorization"]["execution_order"] if item in reserved["authorization"]["edit_paths"]]
            refresh_all = len(writers) > 1 and writers[-1] == slice_id
            existing_task = contract.parent / "tasks" / (identifier + "-repo-refresh.json")
            if phase.artifact_exists(existing_task):
                refresh_all = workflow.guarded_load(existing_task, value).get("repo_refresh_followup_all") is True
            refresh_context = refresh.context(contract, value, repo, slice_id, previous, identifier,
                                              workflow=workflow, reservation=reserved, refresh_all=refresh_all)
            refresh_auth = reserved["authorization"]
            integration = workflow.guarded_load(refresh_context["checkpoint_path"], value)
            source = workflow.manifest(value, repo, integration["start_manifest"])
            scope_path = Path(refresh_context["source_scope_path"])
            with workflow.state.open_directory(scope_path.parent, create=True):
                pass
            implementation.publish_once(contract, scope_path, sorted(source["files"]))
            refresh_task = Path(refresh_context["task_path"])
            if not phase.artifact_exists(refresh_task):
                implementation.artifact_helper(project, "init-task", "--contract", contract, "--repo", repo,
                    "--touched", original_task["touched"], "--baseline", original_task["baseline_dir"],
                    "--evidence-dir", refresh_context["evidence_dir"], "--out", refresh_task, "--slice", slice_id,
                    "--schedule", schedule, "--slice-phase-id", identifier, "--findings", refresh_auth["review_path"],
                    "--round-dir", refresh_context["round_dir"], "--integration-checkpoint", refresh_context["checkpoint_path"],
                    "--integration-followup", *(["--integration-followup-all"] if refresh_context.get("refresh_all") else []),
                    "--source-scope", scope_path)
            expected_refresh = {**original_task, "slice_author_phase_id": identifier, "repo_refresh_phase_id": identifier,
                "evidence_dir": refresh_context["evidence_dir"], "findings": str(workflow.guarded_resolve(refresh_auth["review_path"], value)),
                "round_dir": refresh_context["round_dir"], "integration_checkpoint_path": refresh_context["checkpoint_path"],
                "integration_checkpoint_sha256": refresh_context["checkpoint_sha256"], "source_scope": str(scope_path)}
            if refresh_context.get("refresh_all"):
                expected_refresh.update(repo_refresh_all=True, repo_refresh_followup_all=True)
            workflow.require(workflow.guarded_load(refresh_task, value) == expected_refresh,
                             "Repo finding refresh task differs from the original author scope")
    prefix = response.bound_prompt(value, repo, slice_id, previous_path, previous, task_path,
                                   value["slice_schedules"][repo]["sha256"])
    if phase.artifact_exists(declaration):
        saved, _ = journal.read(declaration)
        prompt = saved.get("prompt")
        if not isinstance(prompt, str) or not prompt.startswith(prefix):
            raise ValueError("Slice repair dispatch differs from the reviewed state")
    else:
        prompt = (prefix + "Repair the current findings within this slice using the installed implementer role. "
                  "Preserve first-touch baselines and unrelated work. Record actual verification evidence for each "
                  "finding, produce the applied result and a capsule draft, and report genuine gaps honestly. "
                  "Return JSON with status done, blocked or interrupted; for done provide absolute applied and "
                  "capsule paths, and optionally an updated matrix. Use the assigned task directories. Invoke each "
                  "workflow helper alone from the project root as python3 -I -B "
                  ".agents/workflows/ship-fix/scripts/<script>.py ...; no cd, assignments, substitution, heredoc, "
                  "pipe, redirection or command chaining.\n" + "SHIP_USAGE="
                  + json.dumps({"run_dir": str(contract.parent), "phase_id": identifier}, separators=(",", ":")) + "\n")
    if attempt:
        prior_id = base if attempt == 1 else base + "-retry-" + str(attempt - 1)
        prior_end = retry.boundary_path(contract, prior_id, value, workflow=workflow)
        runtime.guard(contract, [prior_end])
        reference = {"path": str(prior_end), "sha256": workflow.guarded_sha(prior_end, value)}
        marker = retry.retry.reference_marker(reference)
        if not phase.artifact_exists(declaration):
            prompt += "Read the prior unsuccessful attempt and retry the unresolved findings.\n" + marker + "\n"
        elif prompt.splitlines().count(marker) != 1:
            raise ValueError("Slice repair dispatch does not bind its prior attempt")
    if refresh_context is not None:
        marker = refresh.prompt_marker(refresh_context)
        if not phase.artifact_exists(declaration):
            target = "all original repo findings" if refresh_context.get("refresh_all") else "the assigned original repo findings"
            prompt += ("After the slice fix, use the verification-only repo task to recheck " + target +
                       " against the final source. Return its applied artifact as repo_applied.\n" + marker + "\n")
        elif prompt.splitlines().count(marker) != 1:
            raise ValueError("Slice repair dispatch does not bind the repo finding refresh")
    fields = {"slice_id": slice_id, "action": "review-fix", "agent_id": previous["author_agent_id"],
              "round": previous["latest_review_round"], "previous_state_path": str(previous_path),
              "previous_state_sha256": workflow.guarded_sha(previous_path, value)}
    if attempt:
        _, _, _, recovery_path = retry.validate_chain(contract, value, repo, slice_id, previous_path, previous,
                                                       attempt, datetime.now(timezone.utc).isoformat(), workflow=workflow)
        if recovery_path:
            fields["repair_recovery_path"] = recovery_path
    if not phase.artifact_exists(end):
        if not phase.artifact_exists(operation):
            if verify_models:
                implementation.review.ensure_models(project, contract, host)
            try:
                worker = phase.start(project, contract, identifier, "review-fix", repo, host, executable, prompt,
                                     session_id=previous["author_agent_id"], phase_fields=fields)
            except ValueError:
                marker, *_ = load("slice_repair_preintent").paths(contract, identifier)
                if phase.artifact_exists(marker):
                    return {"status": "running", "phase_id": identifier}
                raise
            return {"status": "running", "phase_id": identifier, "worker_pid": worker["worker_pid"]}
        observed = phase.agent_operation.inspect(operations, identifier)
        if observed["status"] == "absent":
            diagnostic = operations / (identifier + "-worker-stderr")
            runtime.guard(contract, [diagnostic])
            if phase.artifact_exists(diagnostic):
                with journal.open_regular(diagnostic) as handle:
                    error = handle.read().decode("utf-8", errors="replace")
                if error:
                    try:
                        load("slice_repair_preintent").record(contract, value, repo, slice_id, identifier, previous_path,
                            workflow=workflow, journal=journal, agent=phase.agent_operation)
                    except (ValueError, OSError) as exc:
                        return {"status": "blocked", "phase_id": identifier,
                                "reason": "Slice repair source could not be reconciled: " + str(exc),
                                "diagnostic_path": str(diagnostic)}
                    return {"status": "running", "phase_id": identifier}
            if verify_models:
                implementation.review.ensure_models(project, contract, host)
            try:
                worker = phase.start(project, contract, identifier, "review-fix", repo, host, executable, prompt,
                                     session_id=previous["author_agent_id"], phase_fields=fields)
            except ValueError:
                marker, *_ = load("slice_repair_preintent").paths(contract, identifier)
                if phase.artifact_exists(marker):
                    return {"status": "running", "phase_id": identifier}
                raise
            return {"status": "running", "phase_id": identifier, "worker_pid": worker["worker_pid"]}
        if observed["status"] in {"running", "uncertain"}:
            return {"status": ("blocked" if observed.get("binding_status") == "unverified"
                               and observed["status"] == "uncertain" else observed["status"]),
                    "phase_id": identifier,
                    **({"reason": observed["binding_reason"], "observation": observed}
                       if observed.get("binding_status") == "unverified" else {})}
        scope_ok = False
        try:
            implementation.artifact_helper(project, "--task", task_path, "scope-check")
            scope_ok = True
            phase.agent_operation.require_phase_status(observed, "passed")
            handoff = response.decode(observed["agent"]["result"])
            if handoff["status"] != "done":
                raise ValueError("Slice repair did not complete")
            applied, draft, matrix = response.handoff_paths(handoff, evidence, rounds, previous["latest_review_round"])
            runtime.guard(contract, [applied, draft, *([matrix] if matrix else [])])
            repo_applied = None
            if refresh_context is not None:
                repo_review = workflow.guarded_load(refresh_auth["review_path"], value)
                repo_applied = refresh.applied_path(handoff, refresh_context, repo_review["round"])
                runtime.guard(contract, [repo_applied])
                scope = workflow.scope_input(refresh_context["source_scope_path"], value)
                observed_source = workflow.state.capture(value["repo_paths"][repo], scope, previous.get("excludes", []),
                    workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
                repo_findings.validate(value, repo, slice_id, refresh_auth, repo_applied, observed_source, workflow=workflow,
                                       final_refresh=refresh_context.get("refresh_all", False))
            checkpoint = author_dir / "checkpoint.json"
            checkpoint_value = response.checkpoint(identifier, observed["agent"]["session_id"],
                applied, draft, task_path, matrix, hash_file=journal.file_sha256, repo_applied=repo_applied)
        except (ValueError, KeyError, TypeError, OSError):
            outcome = "blocked"
        else:
            implementation.publish_once(contract, checkpoint, checkpoint_value)
            outcome = "passed"
        partial_checkpoint = None
        failure = retry.observed_failure(observed, operations, identifier, agent_operation=phase.agent_operation)
        if outcome != "passed" and failure is not None and scope_ok:
            start_path = contract.parent / "telemetry" / (identifier + "-start.json")
            start, _ = journal.read(start_path)
            partial = retry.capture_partial(value, repo, slice_id, previous, start, workflow=workflow)
            observed_agent = observed.get("agent")
            observed_id = (observed_agent.get("session_id") if isinstance(observed_agent, dict) else observed.get("session_id"))
            if (observed_id == previous["author_agent_id"] and not workflow.state.same_source(
                    start["repair_source"]["manifest"], partial, workflow.repo_read_excludes(value, repo))):
                partial_checkpoint = author_dir / "partial-checkpoint.json"
                expected_checkpoint = retry.checkpoint(value, repo, slice_id, previous_path, previous, identifier,
                                                       start_path, start, partial, workflow=workflow)
                if phase.artifact_exists(partial_checkpoint):
                    saved, _ = journal.read(partial_checkpoint)
                    expected_checkpoint["at"] = saved.get("at") if isinstance(saved, dict) else None
                implementation.publish_once(contract, partial_checkpoint, expected_checkpoint)
        recorded = phase.finish(project, contract, identifier, status=outcome,
                                checkpoint_path=str(checkpoint) if outcome == "passed" else
                                str(partial_checkpoint) if partial_checkpoint else None)
        if recorded["status"] != "recorded":
            return {"status": recorded["status"], "phase_id": identifier}
    boundary, _ = journal.read(end)
    if boundary.get("status") != "passed":
        observation = phase.agent_operation.inspect(operations, identifier, recorded_end=boundary)
        reason = "Slice repair did not produce a valid handoff"
        agent = observation.get("agent")
        if isinstance(agent, dict):
            try:
                reply = response.decode(agent.get("result"))
                if reply.get("status") in {"blocked", "interrupted"} and isinstance(reply.get("reason"), str) and reply["reason"].strip():
                    reason = reply["reason"]
            except (ValueError, KeyError, TypeError):
                pass
        failure = retry.observed_failure(observation, operations, identifier, agent_operation=phase.agent_operation)
        if failure is not None and attempt < limit:
            return {"status": "running", "phase_id": identifier, "reason": "Retrying unsubmitted slice repair"}
        if failure is not None:
            return {"status": "blocked", "phase_id": identifier, "reason": "Slice repair technical retries exhausted",
                    "failure": failure, "technical_retries_used": attempt, "technical_retries_limit": limit}
        return {"status": "blocked", "phase_id": identifier, "reason": reason, "observation": observation,
                "technical_retries_used": attempt, "technical_retries_limit": limit}
    observed = phase.agent_operation.inspect(operations, identifier, recorded_end=boundary)
    handoff = response.decode(observed["agent"]["result"])
    applied, draft, matrix = response.handoff_paths(handoff, evidence, rounds, previous["latest_review_round"])
    runtime.guard(contract, [applied, draft, *([matrix] if matrix else [])])
    repo_applied = None
    if refresh_context is not None:
        repo_review = workflow.guarded_load(refresh_auth["review_path"], value)
        repo_applied = refresh.applied_path(handoff, refresh_context, repo_review["round"])
        runtime.guard(contract, [repo_applied])
    checkpoint = author_dir / "checkpoint.json"
    if (boundary.get("checkpoint_path") != str(checkpoint) or boundary.get("checkpoint_sha256") != journal.file_sha256(checkpoint)
            or journal.read(checkpoint)[0] != response.checkpoint(identifier, boundary["agent_id"], applied, draft,
                task_path, matrix, hash_file=journal.file_sha256, repo_applied=repo_applied)):
        raise ValueError("Slice repair handoff changed after phase end")
    implementation.artifact_helper(project, "--task", task_path, "scope-check")
    capsule = evidence / "capsules" / (identifier + ".json")
    implementation.artifact_helper(project, "--task", task_path, "capsule", draft, "--agent-id", boundary["agent_id"], "--out", capsule)
    touched = workflow.scope_input(original_task["touched"], value)
    capture_scope = set(touched)
    if previous.get("integration_path"):
        capture_scope.update(workflow.event_manifest(value, repo, previous)["files"])
    captured = workflow.state.capture(value["repo_paths"][repo], sorted(capture_scope), previous.get("excludes", []),
                                      workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
    source, verification_source, request_path = (author_dir / name for name in
                                                  ("source.json", "verification-source.json", "transition-request.json"))
    implementation.publish_once(contract, source, captured)
    repo_events = workflow.history(contract.parent / repo, value)
    initial = repo_events[0][2]
    verification = workflow.state.capture(value["repo_paths"][repo], sorted(set(touched) | set(initial.get("source_scope", []))),
                                           initial.get("excludes", []), workflow.repo_read_excludes(value, repo),
                                           policies=workflow.read_policy(value))
    implementation.publish_once(contract, verification_source, verification)
    request = {"status": "edited-unverified", "action": "review-fix", "source_manifest": str(source),
               "base_manifest": previous["base_manifest"], "touched": touched, "repair_phase_id": identifier,
               "applied_path": str(applied), "slice_repair_task_path": str(task_path), "slice_repair_capsule_path": str(capsule),
               "repair_source_manifest": str(verification_source)}
    if matrix is not None:
        request["matrix_path"] = str(matrix)
    if refresh_context is not None:
        request["repo_finding_refresh_task_path"] = refresh_context["task_path"]
        request["repo_finding_refresh_applied_path"] = str(repo_applied)
    implementation.publish_once(contract, request_path, request)
    out = directory / ("state-" + str(len(events) + 1) + ".json")
    implementation.review.helper(project, "slice-transition", "--contract", contract, "--repo", repo,
                                 "--slice", slice_id, "--schedule", schedule, "--file", request_path, "--out", out)
    return {"status": "edited-unverified", "phase_id": identifier, "state_path": str(out), "applied_path": str(applied),
            "technical_retries_used": attempt, "technical_retries_limit": limit}
