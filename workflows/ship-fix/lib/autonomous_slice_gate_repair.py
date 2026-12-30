"""Resume a slice author for a recorded, budgeted pre-review check failure."""

import fcntl
import importlib.util
import json
import os
import re
from pathlib import Path
from datetime import datetime, timezone


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_slice_gate_repair_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


implementation = load("autonomous_implementation")
checks = load("autonomous_slice_checks")
failure = load("slice_gate_failure")
reservation = load("slice_gate_reservation")
response = load("agent_slice_gate_result")
retry = load("slice_gate_retry")
workflow, phase, journal, runtime = implementation.workflow, implementation.phase, implementation.journal, implementation.runtime


def capture_repair_source(value, repo, previous, touched, *, workflow):
    """Keep the integration source in the manifest used for the next transition."""
    scope = set(touched)
    if previous.get("integration_path"):
        integration = workflow.guarded_load(previous["integration_path"], value)
        authority = workflow.guarded_load(integration["authorization_path"], value)
        if authority.get("kind") in {"autonomous-slice-repo-review-v1", "autonomous-slice-plan-gap-v1",
                                     "autonomous-slice-failed-check-v2"}:
            scope.update(workflow.manifest(value, repo, integration["start_manifest"])["files"])
    return workflow.state.capture(value["repo_paths"][repo], sorted(scope), previous.get("excludes", []),
                                  workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))


def advance(project_root, contract_path, repo, slice_id, host, executable, *, verify_models=True):
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Slice gate repair requires absolute project and contract paths")
    value = workflow.contract(str(contract))
    if not value.get("autonomy") or not value.get("telemetry_policy", {}).get("agent_slice_implementation_required"):
        raise ValueError("Slice gate repair requires an autonomous operation-bound contract")
    operations = contract.parent / "operations"
    runtime.guard(contract, [project, Path(executable), operations, operations / "slice-gate-repair-step.lock"])
    with workflow.state.open_directory(operations, create=True) as directory:
        fd = journal.descriptor_paths.open_shared_file("slice-gate-repair-step.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                       0o600, dir_fd=directory)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return _advance(project, contract, value, repo, slice_id, host, executable, verify_models)
        finally:
            os.close(fd)


def _advance(project, contract, value, repo, slice_id, host, executable, verify_models):
    directory = contract.parent / repo / "slices" / slice_id
    events = workflow.history(directory, value)
    if not events or events[-1][2].get("status") not in {"implemented", "edited-unverified", "accepted"}:
        raise ValueError("Slice gate repair requires the current implementation state")
    if events[-1][2].get("status") == "accepted":
        load("slice_dependency_failure").active_checkpoint(contract, value, repo, slice_id, events[-1][1], workflow=workflow)
    workflow.audit_slice_history(str(contract), repo, slice_id, strict=True)
    previous_path, previous = events[-1][1:]
    repo_events = workflow.history(contract.parent / repo, value)
    workflow.validate_history(str(contract), repo)
    current = repo_events[-1][2].get("slice_gate_reservation") if repo_events else None
    if (not isinstance(current, dict) or current.get("slice_id") != slice_id
            or current.get("slice_state_path") != str(previous_path)
            or current.get("slice_state_sha256") != workflow.guarded_sha(previous_path, value)):
        try:
            reserved = reservation.reserve(project, contract, repo, slice_id, workflow=workflow, checks=checks, failure=failure)
        except ValueError as error:
            if str(error) == "Gate-fix budget exhausted":
                return {"status": "blocked", "reason": str(error)}
            raise
        repo_events = workflow.history(contract.parent / repo, value)
        current = reserved["reservation"]
    reservation_path = repo_events[-1][1]
    reservation_sha = workflow.guarded_sha(reservation_path, value)
    base = "auto-slice-gate-fix-" + reservation_sha
    limit = value["autonomy"]["technical_retries"]
    scope_limit = value["autonomy"].get("scope_reconciliation_retries", 0)
    technical_used = scope_used = 0
    identifier = base
    attempt = 0
    for attempt in range(limit + scope_limit + 1):
        identifier = base if attempt == 0 else base + "-retry-" + str(attempt)
        end_path = contract.parent / "telemetry" / (identifier + "-end.json")
        preintent = load("slice_gate_preintent")
        marker, *_ = preintent.paths(contract, identifier)
        runtime.guard(contract, [end_path, marker])
        if phase.artifact_exists(marker):
            try:
                retirement_evidence = preintent.validate(contract, value, repo, slice_id, identifier, previous_path,
                                                         reservation_path, workflow=workflow, journal=journal,
                                                         agent=phase.agent_operation)
            except BlockingIOError:
                return {"status": "running", "phase_id": identifier}
            if technical_used >= limit:
                return {"status": "blocked", "phase_id": identifier, "reason": "Slice gate repair technical retries exhausted",
                        "failure": "pre-intent", "diagnostic_path": str(preintent.paths(contract, identifier)[1]),
                        "evidence_paths": {"retirement": str(marker), "supporting": retirement_evidence},
                        "technical_retries_used": technical_used, "technical_retries_limit": limit,
                        "scope_reconciliation_retries_used": scope_used, "scope_reconciliation_retries_limit": scope_limit}
            technical_used += 1
            continue
        if not phase.artifact_exists(end_path):
            if workflow.guarded_exists(contract.parent / "operations", value):
                for name in workflow.guarded_names(contract.parent / "operations", value):
                    later = re.match(re.escape(base) + r"-retry-([1-9][0-9]*)(?:-|\.)", name)
                    if later and int(later.group(1)) > attempt:
                        raise ValueError("Slice gate repair retry history has a missing earlier boundary")
            break
        end_record, _ = journal.read(end_path)
        if end_record.get("status") == "passed":
            break
        observed = phase.agent_operation.inspect(contract.parent / "operations", identifier, recorded_end=end_record)
        evidence = directory / "gate-repair" / identifier / "evidence"
        checkpoint_path = end_record.get("checkpoint_path")
        expected_checkpoint = directory / "gate-repair" / identifier / "partial-checkpoint.json"
        if checkpoint_path is not None and checkpoint_path != str(expected_checkpoint):
            raise ValueError("Invalid partial slice gate repair checkpoint path")
        runtime.guard(contract, [expected_checkpoint])
        checkpoint_data = (journal.read(Path(checkpoint_path))[0] if isinstance(checkpoint_path, str) else None)
        reconciliation = checkpoint_data.get("reconciliation") if isinstance(checkpoint_data, dict) else None
        category, error = retry.failure_category(observed, contract.parent / "operations", identifier, evidence, reconciliation)
        if category is None:
            break
        used, allowed_limit = (technical_used, limit) if category == "technical" else (scope_used, scope_limit)
        if used >= allowed_limit:
            diagnostic = {}
            if reconciliation is not None:
                report_path = Path(reconciliation.get("path", "")) if isinstance(reconciliation, dict) else Path()
                expected_report = directory / "gate-repair" / identifier / "reconciliation.json"
                if report_path == expected_report and workflow.guarded_sha(report_path, value) == reconciliation.get("sha256"):
                    saved_report = workflow.guarded_load(report_path, value)
                    paths = saved_report.get("report", {}).get("unowned_paths") if isinstance(saved_report, dict) else None
                    if isinstance(paths, list) and all(isinstance(item, str) for item in paths):
                        diagnostic = {"reconciliation_path": str(report_path), "unregistered_paths": paths}
            return {"status": "blocked", "phase_id": identifier,
                    "reason": "Slice gate repair " + ("technical" if category == "technical" else "scope reconciliation") + " retries exhausted",
                    "failure": error, "technical_retries_used": technical_used, "technical_retries_limit": limit,
                    "scope_reconciliation_retries_used": scope_used, "scope_reconciliation_retries_limit": scope_limit,
                    **diagnostic}
        try:
            start_path = contract.parent / "telemetry" / (identifier + "-start.json")
            start_record, _ = journal.read(start_path)
            before, after = start_record["repair_source"]["manifest"], end_record["repair_source"]["manifest"]
            if not workflow.state.same_source(before, after, workflow.repo_read_excludes(value, repo)) or reconciliation is not None:
                if end_record.get("agent_id") != previous["author_agent_id"] or not end_record.get("checkpoint_path"):
                    raise ValueError("Partial gate repair lacks an observed author checkpoint")
                next_id = base + "-retry-" + str(attempt + 1)
                next_start = contract.parent / "telemetry" / (next_id + "-start.json")
                runtime.guard(contract, [next_start])
                if not phase.artifact_exists(next_start):
                    partial = retry.common_retry.capture_partial(value, repo, slice_id, previous, start_record, workflow=workflow)
                    if partial != after:
                        raise ValueError("Partial gate repair changed after its recorded boundary")
                    if reconciliation is not None:
                        report = workflow.guarded_load(reconciliation["path"], value)
                        inventory = workflow.capture_non_git_inventory(value, repo)
                        workflow.state.match_source(inventory, report["report"]["source"], workflow.repo_read_excludes(value, repo))
                recovery_path = directory / "gate-repair" / identifier / "recovery.json"
                runtime.guard(contract, [recovery_path])
                expected_recovery = retry.recovery(value, repo, slice_id, identifier, next_id, previous, start_path, end_path,
                                                   start_record, end_record, current, workflow=workflow, reconciliation=reconciliation)
                if phase.artifact_exists(recovery_path):
                    saved, _ = journal.read(recovery_path)
                    expected_recovery["at"] = saved.get("at") if isinstance(saved, dict) else None
                implementation.publish_once(contract, recovery_path, expected_recovery)
            retry.validate_chain(contract, value, repo, slice_id, previous_path, previous, reservation_path,
                                 attempt + 1, datetime.now(timezone.utc).isoformat(), workflow=workflow)
            if category == "technical":
                technical_used += 1
            else:
                scope_used += 1
        except ValueError as exc:
            return {"status": "blocked", "phase_id": identifier, "reason": str(exc), "failure": error}
    original_phase = events[0][2].get("implementation_phase_id")
    original_task_path = events[0][2].get("implementation_task_path")
    if not isinstance(original_phase, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", original_phase) or not original_task_path:
        raise ValueError("Slice gate repair lacks its original operation-bound author")
    operations = contract.parent / "operations"
    runtime.guard(contract, [operations, Path(original_task_path)])
    original_operation = phase.agent_operation.load_task(operations, original_phase, check_live_role=False)
    role_path = project / (".codex/agents/implementer.toml" if host == "codex" else ".claude/agents/implementer.md")
    runtime.guard(contract, [role_path])
    if (original_operation.get("role") != "implementer" or original_operation.get("host") != host
            or original_operation.get("role_sha256") != journal.file_sha256(role_path)):
        raise ValueError("Slice gate repair role differs from the original author session")
    original_task, _ = journal.read(Path(original_task_path))
    author_dir = directory / "gate-repair" / identifier
    evidence, task_path = author_dir / "evidence", contract.parent / "tasks" / (identifier + ".json")
    end, operation = contract.parent / "telemetry" / (identifier + "-end.json"), operations / (identifier + "-task.json")
    declaration = operations / (identifier + "-dispatch.json")
    runtime.guard(contract, [author_dir, evidence, task_path, end, operation, declaration])
    schedule = value["slice_schedules"][repo]["path"]
    if not phase.artifact_exists(task_path):
        implementation.artifact_helper(project, "init-task", "--contract", contract, "--repo", repo,
            "--touched", original_task["touched"], "--baseline", original_task["baseline_dir"], "--evidence-dir", evidence,
            "--out", task_path, "--slice", slice_id, "--schedule", schedule, "--slice-phase-id", identifier)
    task, _ = journal.read(task_path)
    if task != {**original_task, "slice_author_phase_id": identifier, "evidence_dir": str(evidence)}:
        raise ValueError("Prepared slice gate repair task differs from the original scope")
    prefix = response.bound_prompt(value, repo, slice_id, previous_path, previous, task_path,
                                   value["slice_schedules"][repo]["sha256"], current)
    if phase.artifact_exists(declaration):
        saved, _ = journal.read(declaration)
        prompt = saved.get("prompt")
        if not isinstance(prompt, str) or not prompt.startswith(prefix):
            raise ValueError("Slice gate repair dispatch differs from its reserved failure")
    else:
        prompt = (prefix + "Repair the recorded failed checks inside this slice using the installed implementer role. "
                  "Preserve first-touch baselines and unrelated work. Do not claim independent review or final acceptance. "
                  "Return JSON with status done, blocked or interrupted; for done provide an absolute capsule draft path "
                  "and optionally an updated matrix. Use the assigned task directories and invoke each workflow helper "
                  "alone from the project root as python3 -I -B .agents/workflows/ship-fix/scripts/<script>.py ...; "
                  "no cd, assignments, substitution, heredoc, pipe, redirection or command chaining.\n"
                  + "SHIP_USAGE=" + json.dumps({"run_dir": str(contract.parent), "phase_id": identifier}, separators=(",", ":")) + "\n")
    if attempt:
        prior_id = base if attempt == 1 else base + "-retry-" + str(attempt - 1)
        prior_end = retry.boundary_path(contract, prior_id, value, workflow=workflow)
        runtime.guard(contract, [prior_end])
        marker = retry.common_retry.retry.reference_marker({"path": str(prior_end),
                                                              "sha256": workflow.guarded_sha(prior_end, value)})
        if not phase.artifact_exists(declaration):
            prompt += "Read the prior unsuccessful attempt and retry the failed checks.\n" + marker + "\n"
        elif prompt.splitlines().count(marker) != 1:
            raise ValueError("Slice gate repair dispatch does not bind its prior attempt")
    fields = {"slice_id": slice_id, "action": "gate-fix", "agent_id": previous["author_agent_id"],
              "previous_state_path": str(previous_path), "previous_state_sha256": workflow.guarded_sha(previous_path, value),
              "gate_reservation_state_path": str(reservation_path), "gate_reservation_state_sha256": reservation_sha}
    if attempt:
        _, _, _, recovery_path, _, pending, report = retry.validate_chain(contract, value, repo, slice_id, previous_path, previous, reservation_path,
                                                       attempt, datetime.now(timezone.utc).isoformat(), workflow=workflow)
        if recovery_path:
            fields["repair_recovery_path"] = recovery_path
        if pending:
            workflow.require(recovery_path and report is not None, "Unregistered slice gate changes lack reconciliation")
            recovery_data = workflow.guarded_load(recovery_path, value)
            marker = response.reconciliation_marker(recovery_data["reconciliation"], pending)
            if not phase.artifact_exists(declaration):
                prompt += ("Inspect the recorded unregistered changes and their initial baseline. Use adopt-edit only for "
                           "changes needed by this slice; preserve unfamiliar work and report an explicit blocker.\n" + marker + "\n")
            elif prompt.splitlines().count(marker) != 1:
                raise ValueError("Slice gate repair dispatch does not bind its reconciliation")
    if not phase.artifact_exists(end):
        if not phase.artifact_exists(operation):
            if verify_models:
                implementation.review.ensure_models(project, contract, host)
            try:
                worker = phase.start(project, contract, identifier, "gate-fix", repo, host, executable, prompt,
                                     session_id=previous["author_agent_id"], phase_fields=fields)
            except ValueError:
                marker, *_ = load("slice_gate_preintent").paths(contract, identifier)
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
                        load("slice_gate_preintent").record(contract, value, repo, slice_id, identifier, previous_path,
                            reservation_path, workflow=workflow, journal=journal, agent=phase.agent_operation)
                    except (ValueError, OSError) as exc:
                        return {"status": "blocked", "phase_id": identifier,
                                "reason": "Slice gate repair source could not be reconciled: " + str(exc),
                                "diagnostic_path": str(diagnostic)}
                    return {"status": "running", "phase_id": identifier}
            if verify_models:
                implementation.review.ensure_models(project, contract, host)
            try:
                worker = phase.start(project, contract, identifier, "gate-fix", repo, host, executable, prompt,
                                     session_id=previous["author_agent_id"], phase_fields=fields)
            except ValueError:
                marker, *_ = load("slice_gate_preintent").paths(contract, identifier)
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
        reconciliation_ref = None
        try:
            implementation.artifact_helper(project, "--task", task_path, "scope-check")
            scope_ok = True
        except ValueError:
            if value.get("telemetry_policy", {}).get("non_git_inventory_required"):
                try:
                    report = json.loads(implementation.artifact_helper(project, "--task", task_path, "scope-check", "--reconcile"))
                    workflow.require(isinstance(report, dict) and report.get("schema_version") == 1
                                     and isinstance(report.get("unowned_paths"), list) and report["unowned_paths"],
                                     "Invalid slice gate reconciliation observation")
                    start_path = contract.parent / "telemetry" / (identifier + "-start.json")
                    report_path = author_dir / "reconciliation.json"
                    record = {"schema_version": 1, "phase_id": identifier, "start_sha256": workflow.guarded_sha(start_path, value),
                              "task_sha256": workflow.guarded_sha(task_path, value), "at": datetime.now(timezone.utc).isoformat(),
                              "touched": workflow.scope_input(original_task["touched"], value), "report": report}
                except (ValueError, KeyError, TypeError, OSError):
                    reconciliation_ref = None
                else:
                    with workflow.state.open_directory(author_dir, create=True):
                        pass
                    if phase.artifact_exists(report_path):
                        saved, _ = journal.read(report_path)
                        record["at"] = saved.get("at") if isinstance(saved, dict) else None
                    implementation.publish_once(contract, report_path, record)
                    reconciliation_ref = {"path": str(report_path), "sha256": workflow.guarded_sha(report_path, value)}
        try:
            if not scope_ok:
                raise ValueError("Slice gate repair scope needs reconciliation")
            phase.agent_operation.require_phase_status(observed, "passed")
            handoff = response.decode(observed["agent"]["result"])
            if handoff["status"] != "done":
                raise ValueError("Slice gate repair did not complete")
            draft, matrix = response.handoff_paths(handoff, evidence)
            runtime.guard(contract, [draft, *([matrix] if matrix else [])])
            checkpoint = author_dir / "checkpoint.json"
            checkpoint_value = response.checkpoint(identifier, observed["agent"]["session_id"],
                draft, task_path, matrix, hash_file=journal.file_sha256)
        except (ValueError, KeyError, TypeError, OSError):
            outcome = "blocked"
        else:
            implementation.publish_once(contract, checkpoint, checkpoint_value)
            outcome = "passed"
        partial_checkpoint = None
        category, error = retry.failure_category(observed, operations, identifier, evidence, reconciliation_ref)
        if outcome != "passed" and category is not None and (scope_ok or reconciliation_ref is not None):
            start_path = contract.parent / "telemetry" / (identifier + "-start.json")
            start, _ = journal.read(start_path)
            partial = retry.common_retry.capture_partial(value, repo, slice_id, previous, start, workflow=workflow)
            observed_agent = observed.get("agent")
            observed_id = (observed_agent.get("session_id") if isinstance(observed_agent, dict) else observed.get("session_id"))
            if (observed_id == previous["author_agent_id"] and (reconciliation_ref is not None or not workflow.state.same_source(
                    start["repair_source"]["manifest"], partial, workflow.repo_read_excludes(value, repo)))):
                partial_checkpoint = author_dir / "partial-checkpoint.json"
                expected_checkpoint = retry.checkpoint(value, repo, slice_id, previous_path, previous, identifier,
                                                       start_path, partial, current, workflow=workflow, reconciliation=reconciliation_ref)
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
        observed = phase.agent_operation.inspect(operations, identifier, recorded_end=boundary)
        checkpoint_path = boundary.get("checkpoint_path")
        expected_checkpoint = author_dir / "partial-checkpoint.json"
        if checkpoint_path is not None and checkpoint_path != str(expected_checkpoint):
            raise ValueError("Invalid partial slice gate repair checkpoint path")
        runtime.guard(contract, [expected_checkpoint])
        checkpoint_data = (journal.read(Path(checkpoint_path))[0] if isinstance(checkpoint_path, str) else None)
        reconciliation = checkpoint_data.get("reconciliation") if isinstance(checkpoint_data, dict) else None
        category, error = retry.failure_category(observed, operations, identifier, evidence, reconciliation)
        if category is not None:
            return {"status": "running", "phase_id": identifier, "reason": "Retrying unsubmitted slice gate repair"}
        reason = "Slice gate repair did not produce a valid handoff"
        author = observed.get("agent")
        if isinstance(author, dict):
            try:
                reply = response.decode(author.get("result"))
                if reply.get("status") in {"blocked", "interrupted"} and isinstance(reply.get("reason"), str) and reply["reason"].strip():
                    reason = reply["reason"]
            except (ValueError, KeyError, TypeError):
                pass
        return {"status": "blocked", "phase_id": identifier, "reason": reason}
    observed = phase.agent_operation.inspect(operations, identifier, recorded_end=boundary)
    handoff = response.decode(observed["agent"]["result"])
    draft, matrix = response.handoff_paths(handoff, evidence)
    runtime.guard(contract, [draft, *([matrix] if matrix else [])])
    checkpoint = author_dir / "checkpoint.json"
    if (boundary.get("checkpoint_path") != str(checkpoint) or boundary.get("checkpoint_sha256") != journal.file_sha256(checkpoint)
            or journal.read(checkpoint)[0] != response.checkpoint(identifier, boundary["agent_id"], draft, task_path, matrix,
                hash_file=journal.file_sha256)):
        raise ValueError("Slice gate repair handoff changed after phase end")
    implementation.artifact_helper(project, "--task", task_path, "scope-check")
    capsule = evidence / "capsules" / (identifier + ".json")
    implementation.artifact_helper(project, "--task", task_path, "capsule", draft, "--agent-id", boundary["agent_id"], "--out", capsule)
    touched = workflow.scope_input(original_task["touched"], value)
    failure_record = workflow.guarded_load(current["path"], value)
    dependency = failure_record.get("dependency_checkpoint")
    capture_previous = {**previous, "integration_path": dependency["path"]} if dependency else previous
    captured = capture_repair_source(value, repo, capture_previous, touched, workflow=workflow)
    source, request_path = author_dir / "source.json", author_dir / "transition-request.json"
    implementation.publish_once(contract, source, captured)
    request = {"status": "edited-unverified", "action": "gate-fix", "source_manifest": str(source),
               "base_manifest": previous["base_manifest"], "touched": touched, "repair_phase_id": identifier,
               "slice_gate_task_path": str(task_path), "slice_gate_capsule_path": str(capsule)}
    if dependency:
        request["integration_path"] = dependency["path"]
    if matrix is not None:
        request["matrix_path"] = str(matrix)
    implementation.publish_once(contract, request_path, request)
    out = directory / ("state-" + str(len(events) + 1) + ".json")
    implementation.review.helper(project, "slice-transition", "--contract", contract, "--repo", repo,
                                 "--slice", slice_id, "--schedule", schedule, "--file", request_path, "--out", out)
    return {"status": "edited-unverified", "phase_id": identifier, "state_path": str(out)}
