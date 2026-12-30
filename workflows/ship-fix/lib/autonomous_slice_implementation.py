"""Dispatch one initial slice author and bind the result to slice history."""

import importlib.util
import json
import os
from pathlib import Path
from datetime import datetime, timezone


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_slice_author_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


implementation = load("autonomous_implementation")
binding = load("slice_author_binding")
retry = load("slice_author_retry")
classifier = load("agent_implementation_retry")
workflow = implementation.workflow
phase = implementation.phase
journal = implementation.journal
runtime = implementation.runtime


def select_attempt(project, contract, value, repo, slice_id, base):
    limit = value["autonomy"]["technical_retries"]
    scope_limit = value["autonomy"].get("scope_reconciliation_retries", 0)
    technical_used = scope_used = 0
    operations = contract.parent / "operations"
    for number in range(limit + scope_limit + 1):
        identifier = retry.identifier(base, number)
        end_path = contract.parent / "telemetry" / (identifier + "-end.json")
        preintent = load("slice_author_preintent")
        marker, *_ = preintent.paths(contract, identifier)
        runtime.guard(contract, [end_path, marker])
        if phase.artifact_exists(marker):
            try:
                retirement_evidence = preintent.validate(contract, value, repo, slice_id, identifier, workflow=workflow,
                                                         journal=journal, agent=phase.agent_operation)
            except BlockingIOError:
                return identifier, number, {"status": "running", "phase_id": identifier}
            if technical_used >= limit:
                return identifier, number, {"status": "blocked", "phase_id": identifier,
                    "reason": "Slice implementation technical retries exhausted", "failure": "pre-intent",
                    "diagnostic_path": str(preintent.paths(contract, identifier)[1]),
                    "evidence_paths": {"retirement": str(marker), "supporting": retirement_evidence},
                    "technical_retries_used": technical_used, "technical_retries_limit": limit,
                    "scope_reconciliation_retries_used": scope_used, "scope_reconciliation_retries_limit": scope_limit}
            technical_used += 1
            continue
        if not phase.artifact_exists(end_path):
            return identifier, number, None
        end, _ = journal.read(end_path)
        if end.get("status") not in {"passed", "failed", "blocked", "interrupted"}:
            raise ValueError("Invalid slice author phase status")
        recorded = phase.finish(project, contract, identifier, status=end["status"], checkpoint_path=end.get("checkpoint_path"))
        if recorded.get("status") != "recorded":
            return identifier, number, {"status": "uncertain", "phase_id": identifier}
        evidence = contract.parent / repo / "slices" / slice_id / "author" / identifier / "evidence"
        decision_path = retry.decision_path(contract, repo, slice_id, identifier)
        runtime.guard(contract, [decision_path])
        previous = journal.read(decision_path)[0] if phase.artifact_exists(decision_path) else None
        failure = classifier.failure_for_decision(recorded["observation"], evidence, previous)
        if (failure is None and end.get("status") == "blocked"
                and value.get("telemetry_policy", {}).get("non_git_inventory_required")
                and classifier.completed_handoff(recorded["observation"])):
            failure = "scope-reconciliation"
        if failure is None:
            return identifier, number, None
        scope_attempt = failure == "scope-reconciliation"
        used, allowed = (scope_used, scope_limit) if scope_attempt else (technical_used, limit)
        if used >= allowed:
            diagnostic = {}
            reconciliation_error = None
            if value.get("telemetry_policy", {}).get("non_git_inventory_required"):
                try:
                    task_path = contract.parent / "tasks" / (identifier + ".json")
                    runtime.guard(contract, [task_path])
                    report = json.loads(implementation.artifact_helper(project, "--task", task_path, "scope-check", "--reconcile"))
                    paths = report.get("unowned_paths") if isinstance(report, dict) else None
                    if isinstance(paths, list) and paths and all(isinstance(item, str) for item in paths):
                        diagnostic["unregistered_paths"] = paths
                except (ValueError, OSError, KeyError) as error:
                    reconciliation_error = str(error)
            if scope_attempt and not diagnostic:
                return identifier, number, {"status": "blocked", "phase_id": identifier,
                    "reason": "Slice implementation left unresolved scope: " + (reconciliation_error or "no unregistered paths"),
                    "failure": failure, "technical_retries_used": technical_used, "technical_retries_limit": limit,
                    "scope_reconciliation_retries_used": scope_used, "scope_reconciliation_retries_limit": scope_limit}
            return identifier, number, {"status": "blocked", "phase_id": identifier,
                "reason": "Slice implementation scope reconciliation retries exhausted" if scope_attempt else
                          "Slice implementation technical retries exhausted", "failure": failure, **diagnostic,
                "technical_retries_used": technical_used, "technical_retries_limit": limit,
                "scope_reconciliation_retries_used": scope_used, "scope_reconciliation_retries_limit": scope_limit}
        task_path = contract.parent / "tasks" / (identifier + ".json")
        touched_path = contract.parent / "tasks" / (base + "-touched.json")
        runtime.guard(contract, [decision_path, task_path, touched_path, Path(value["repo_paths"][repo])])
        if phase.artifact_exists(decision_path):
            retry.validate_chain(contract, value, repo, slice_id, base, number + 1,
                                 datetime.now(timezone.utc).isoformat(), workflow=workflow)
            if scope_attempt:
                scope_used += 1
            else:
                technical_used += 1
            continue
        locks = journal.repository_locks.paths([value["repo_paths"][repo]], write=True)
        runtime.guard(contract, [Path(item["path"]) for item in locks])
        deadline = journal.autonomous_deadline(str(contract))
        held = journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None)
        try:
            try:
                reconciliation = None
                try:
                    implementation.artifact_helper(project, "--task", task_path, "scope-check")
                except ValueError:
                    if not value.get("telemetry_policy", {}).get("non_git_inventory_required"):
                        raise
                    reconciliation = json.loads(implementation.artifact_helper(project, "--task", task_path,
                                                                                "scope-check", "--reconcile"))
                    workflow.require(isinstance(reconciliation, dict) and reconciliation.get("schema_version") == 1
                                     and isinstance(reconciliation.get("unowned_paths"), list)
                                     and bool(reconciliation["unowned_paths"]), "Invalid slice reconciliation observation")
                if scope_attempt:
                    workflow.require(reconciliation is not None, "No unregistered slice changes require reconciliation")
                touched = workflow.scope_input(touched_path, value)
                allowed_paths = sorted(set(touched) | set(reconciliation["unowned_paths"] if reconciliation else []))
                observation = binding.observe(contract, value, repo, slice_id, workflow=workflow, allowed_touched=allowed_paths)
                at = datetime.now(timezone.utc).isoformat()
                binding.verify_historical(contract, value, repo, slice_id, observation, at,
                                          workflow=workflow, allowed_touched=allowed_paths)
            except (ValueError, OSError, KeyError) as error:
                return identifier, number, {"status": "blocked", "phase_id": identifier,
                    "reason": "Slice implementation left unresolved scope: " + str(error), "failure": failure}
            decision = {"schema_version": 1, "phase_id": identifier, "at": at,
                "end_sha256": workflow.guarded_sha(end_path, value), "task_sha256": workflow.guarded_sha(task_path, value),
                "failure": failure, "touched": touched, "observation": observation}
            if reconciliation is not None:
                decision["reconciliation"] = reconciliation
            with workflow.state.open_directory(decision_path.parent, create=True):
                pass
            implementation.publish_once(contract, decision_path, decision)
            if scope_attempt:
                scope_used += 1
            else:
                technical_used += 1
        finally:
            for fd in reversed(held):
                os.close(fd)
    raise ValueError("Slice implementation retry selection failed")


def advance(project_root, contract_path, repo, slice_id, host, executable, *, verify_models=False):
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Slice implementation requires absolute project and contract paths")
    workflow.state.relative_path(slice_id)
    value = workflow.contract(str(contract))
    if not value.get("autonomy") or not value.get("telemetry_policy", {}).get("agent_slice_implementation_required"):
        raise ValueError("Slice implementation requires the bound author policy and autonomy authorization")
    declaration = value.get("slice_schedules", {}).get(repo, {})
    schedule = declaration.get("path")
    workflow.selected_slice(value, repo, slice_id, schedule)
    repo_events = workflow.history(contract.parent / repo, value)
    if not repo_events or repo_events[-1][2].get("status") != "ready":
        raise ValueError("Slice implementation requires a ready repository")
    workflow.validate_history(str(contract), repo)
    if workflow.history(contract.parent / repo / "slices" / slice_id, value):
        raise ValueError("Slice implementation already has a lifecycle state")
    ready_path, ready = repo_events[-1][1:]
    ready_ref = {"path": str(ready_path), "sha256": workflow.guarded_sha(ready_path, value)}
    metadata = contract.parent / "run.json"
    runtime.guard(contract, [metadata])
    metadata_record, metadata_hash = journal.read(metadata)
    started = implementation.response.validate_run_metadata(metadata_record, value, require=workflow.require,
                                                              timestamp=workflow.timestamp)
    if started > workflow.timestamp(ready["at"]):
        raise ValueError("Slice ready state predates the run")
    base = retry.base_identifier(value, repo, slice_id, ready_ref, declaration["sha256"], state=workflow.state)
    identifier, attempt, stopped = select_attempt(project, contract, value, repo, slice_id, base)
    if stopped is not None:
        return stopped
    counts = {"technical_retries_used": 0, "scope_reconciliation_retries_used": 0}
    for number in range(attempt):
        prior_id = retry.identifier(base, number)
        marker, *_ = load("slice_author_preintent").paths(contract, prior_id)
        runtime.guard(contract, [marker])
        path = marker if phase.artifact_exists(marker) else retry.decision_path(contract, repo, slice_id, prior_id)
        runtime.guard(contract, [path])
        decision, _ = journal.read(path)
        key = "scope_reconciliation_retries_used" if decision.get("failure") == "scope-reconciliation" else "technical_retries_used"
        counts[key] += 1
    task = contract.parent / "tasks" / (identifier + ".json")
    touched = contract.parent / "tasks" / (base + "-touched.json")
    evidence = contract.parent / repo / "slices" / slice_id / "author" / identifier / "evidence"
    operations = contract.parent / "operations"
    dispatch = operations / (identifier + "-dispatch.json")
    operation = operations / (identifier + "-task.json")
    end_path = contract.parent / "telemetry" / (identifier + "-end.json")
    runtime.guard(contract, [project, Path(executable), task, touched, evidence, dispatch, operation, end_path])
    if not phase.artifact_exists(task):
        implementation.artifact_helper(project, "init-task", "--contract", contract, "--repo", repo,
            "--touched", touched, "--baseline", ready["baseline_dir"], "--evidence-dir", evidence, "--out", task,
            "--slice", slice_id, "--schedule", schedule, "--slice-phase-id", identifier)
    expected_prefix = binding.prompt_prefix(value, repo, slice_id, ready_ref, task, declaration["sha256"], metadata_hash)
    if phase.artifact_exists(dispatch):
        saved, _ = journal.read(dispatch)
        prompt = saved.get("prompt")
        if not isinstance(prompt, str) or not prompt.startswith(expected_prefix):
            raise ValueError("Recorded slice author does not bind the ready state")
    else:
        context = {"CONTRACT_PATH": str(contract), "REPO": repo, "REPO_PATH": value["repo_paths"][repo],
                   "RUN_DIR": str(contract.parent), "TASK_PATH": str(task), "SLICE_ID": slice_id,
                   "SCHEDULE_PATH": schedule, "APPROVED_PLAN": value.get("approved_snapshot"),
                   "RUN_METADATA": str(metadata),
                   "PROTOCOL_PATH": str(project / ".agents/workflows/ship-fix/PROTOCOL.md"),
                   "HELPER_PATH": str(project / implementation.review.HELPER),
                   "READ_EXCLUDES": workflow.repo_read_excludes(value, repo)}
        if attempt:
            prior = retry.identifier(base, attempt - 1)
            marker, *_ = load("slice_author_preintent").paths(contract, prior)
            runtime.guard(contract, [marker])
            previous = marker if phase.artifact_exists(marker) else retry.decision_path(contract, repo, slice_id, prior)
            context["PREVIOUS_ATTEMPT"] = {"path": str(previous), "sha256": workflow.guarded_sha(previous, value)}
        prompt = (expected_prefix + "Implement only the assigned slice using the installed implementer role. "
                  "Read the approved plan snapshot when present; for a fix read the original run description "
                  "and the contract's acceptance requirements. "
                  "If PREVIOUS_ATTEMPT is present, read its recorded failure and continue the preserved partial work "
                  "from the current files; do not assume the previous author completed the slice. "
                  "If it contains a reconciliation report, inspect each unregistered path and its preserved run-start "
                  "baseline. Use adopt-edit only for changes needed by this slice; preserve unfamiliar work and report "
                  "unresolved ownership rather than guessing. Run scope-check again before handoff. "
                  "Use first-touch baselines and artifact helpers, preserve unrelated work and do not claim independent "
                  "review. Return JSON with status done, blocked or interrupted; for done include absolute matrix and "
                  "capsule draft paths. Put the matrix directly under evidence/matrix as a .json file and the capsule "
                  "draft under evidence. Invoke each workflow helper alone from the project root as "
                  "python3 -I -B .agents/workflows/ship-fix/scripts/<script>.py ...; no cd, assignments, "
                  "substitution, heredoc, pipe, redirection or command chaining.\nInputs (JSON):\n"
                  + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n"
                  + "SHIP_USAGE=" + json.dumps({"run_dir": str(contract.parent), "phase_id": identifier},
                                               ensure_ascii=True, separators=(",", ":")) + "\n")
    if not phase.artifact_exists(end_path):
        if not phase.artifact_exists(operation):
            if verify_models:
                implementation.review.ensure_models(project, contract, host)
            try:
                phase.start(project, contract, identifier, "implement", repo, host, executable, prompt,
                            phase_fields={"slice_id": slice_id})
            except ValueError:
                marker, *_ = load("slice_author_preintent").paths(contract, identifier)
                if phase.artifact_exists(marker):
                    return {"status": "running", "phase_id": identifier}
                raise
            return {"status": "running", "phase_id": identifier}
        observed = phase.agent_operation.inspect(operations, identifier)
        if observed["status"] == "absent":
            diagnostic = operations / (identifier + "-worker-stderr")
            runtime.guard(contract, [diagnostic])
            if phase.artifact_exists(diagnostic):
                with journal.open_regular(diagnostic) as handle:
                    error = handle.read().decode("utf-8", errors="replace")
                if error:
                    try:
                        load("slice_author_preintent").record(contract, value, repo, slice_id, identifier, touched,
                            workflow=workflow, journal=journal, agent=phase.agent_operation, binding=binding)
                    except (ValueError, OSError) as exc:
                        return {"status": "blocked", "phase_id": identifier,
                                "reason": "Slice author source could not be reconciled: " + str(exc),
                                "diagnostic_path": str(diagnostic)}
                    return {"status": "running", "phase_id": identifier}
            if verify_models:
                implementation.review.ensure_models(project, contract, host)
            try:
                phase.start(project, contract, identifier, "implement", repo, host, executable, prompt,
                            phase_fields={"slice_id": slice_id})
            except ValueError:
                marker, *_ = load("slice_author_preintent").paths(contract, identifier)
                if phase.artifact_exists(marker):
                    return {"status": "running", "phase_id": identifier}
                raise
            return {"status": "running", "phase_id": identifier}
        if observed["status"] in {"running", "uncertain"}:
            return {"status": ("blocked" if observed.get("binding_status") == "unverified"
                               and observed["status"] == "uncertain" else observed["status"]),
                    "phase_id": identifier,
                    **({"reason": observed["binding_reason"], "observation": observed}
                       if observed.get("binding_status") == "unverified" else {})}
        scope_failed = False
        try:
            implementation.artifact_helper(project, "--task", task, "scope-check")
        except ValueError:
            scope_failed = True
        try:
            if scope_failed:
                raise ValueError("Slice scope needs reconciliation")
            phase.agent_operation.require_phase_status(observed, "passed")
            handoff = implementation.response.decode(observed["agent"]["result"])
            if handoff["status"] != "done":
                raise ValueError("Slice author did not finish")
            matrix, draft = implementation.handoff_paths(contract, evidence, handoff)
            checkpoint = evidence.parent / "checkpoint.json"
            checkpoint_value = implementation.response.checkpoint(
                identifier, observed["agent"]["session_id"], matrix, draft, task, hash_file=journal.file_sha256)
        except (ValueError, KeyError, TypeError, OSError):
            outcome = "blocked"
        else:
            implementation.publish_once(contract, checkpoint, checkpoint_value)
            outcome = "passed"
        recorded = phase.finish(project, contract, identifier, status=outcome,
                                checkpoint_path=str(checkpoint) if outcome == "passed" else None)
        if recorded["status"] != "recorded":
            return {"status": recorded["status"], "phase_id": identifier}
        if (classifier.technical_failure(recorded["observation"], evidence=evidence) is not None
                or scope_failed and value.get("telemetry_policy", {}).get("non_git_inventory_required")
                   and classifier.completed_handoff(recorded["observation"])):
            return {"status": "running", "phase_id": identifier}
    end, _ = journal.read(end_path)
    if end.get("status") != "passed":
        observation = phase.agent_operation.inspect(operations, identifier, recorded_end=end)
        reason = "Slice author did not produce a valid handoff"
        agent = observation.get("agent")
        if isinstance(agent, dict):
            try:
                reply = implementation.response.decode(agent.get("result"))
                if reply.get("status") in {"blocked", "interrupted"} and isinstance(reply.get("reason"), str) and reply["reason"].strip():
                    reason = reply["reason"]
            except (ValueError, KeyError, TypeError):
                pass
        return {"status": "blocked", "phase_id": identifier, "phase_status": end.get("status"),
                "reason": reason, "observation": observation, **counts}
    observed = phase.agent_operation.inspect(operations, identifier, recorded_end=end)
    handoff = implementation.response.decode(observed["agent"]["result"])
    matrix, draft = implementation.handoff_paths(contract, evidence, handoff)
    implementation.artifact_helper(project, "--task", task, "scope-check")
    capsule = evidence / "capsules" / (identifier + ".json")
    implementation.artifact_helper(project, "--task", task, "capsule", draft, "--agent-id", end["agent_id"], "--out", capsule)
    start_path = contract.parent / "telemetry" / (identifier + "-start.json")
    start, _ = journal.read(start_path)
    names = workflow.scope_input(touched, value)
    if attempt:
        first, _, _, _ = retry.validate_chain(contract, value, repo, slice_id, base, attempt, start["at"],
                                               workflow=workflow, final_touched=names)
    else:
        first = start["slice_author_source"]
    base_snapshot = binding.project_base(first, names, workflow=workflow)
    author_root = evidence.parent
    base_path, final_path = author_root / "base.json", author_root / "source.json"
    runtime.guard(contract, [base_path, final_path])
    implementation.publish_once(contract, base_path, base_snapshot)
    final = workflow.state.capture(value["repo_paths"][repo], names, read_excludes=workflow.repo_read_excludes(value, repo),
                                   policies=workflow.read_policy(value))
    implementation.publish_once(contract, final_path, final)
    request_path = author_root / "transition-request.json"
    request = {"status": "implemented", "source_manifest": str(final_path), "base_manifest": str(base_path),
               "touched": names, "author_agent_id": end["agent_id"], "matrix_path": str(matrix),
               "implementation_phase_id": identifier, "implementation_task_path": str(task),
               "implementation_capsule_path": str(capsule)}
    implementation.publish_once(contract, request_path, request)
    out = contract.parent / repo / "slices" / slice_id / "state-1.json"
    implementation.review.helper(project, "slice-transition", "--contract", contract, "--repo", repo,
                                 "--slice", slice_id, "--schedule", schedule, "--file", request_path, "--out", out)
    return {"status": "implemented", "phase_id": identifier, "state_path": str(out), "capsule_path": str(capsule),
            **counts, "technical_retries_limit": value["autonomy"]["technical_retries"],
            "scope_reconciliation_retries_limit": value["autonomy"].get("scope_reconciliation_retries", 0)}
