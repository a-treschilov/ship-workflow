"""Bind a resumed slice author to exact repository-review findings."""

import importlib.util
import json
import os
import re
from pathlib import Path
import threading
from datetime import datetime, timezone


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_repo_repair_dispatch_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


checkpoint = load("slice_repo_repair_checkpoint")
authorization = load("slice_repo_repair_authorization")
agent = load("agent_operation")
response = load("agent_slice_repair_result")
retry = load("slice_repo_repair_retry")
reservation = load("slice_repo_repair_reservation")
final_refresh = load("slice_repo_final_refresh")
repo_findings = load("slice_repo_repair_findings")
reconciliation = load("slice_repo_scope_reconciliation")
git_inventory = load("git_slice_inventory")


def bound_prompt(value, repo, slice_id, checkpoint_path, checkpoint_sha, checkpoint_record, auth, review, *, workflow):
    """Use the reviewed findings and approved paths as the exact author handoff."""
    workflow.require(checkpoint_record.get("mode") == "repair", "Dependency rechecks do not dispatch an author")
    workflow.require(checkpoint_record.get("slice_id") == slice_id and checkpoint_record.get("repo") == repo,
                     "Slice integration checkpoint belongs to another slice")
    mapping = auth["finding_slices"]
    identifiers = sorted(identifier for identifier, owners in mapping.items() if slice_id in owners)
    workflow.require(identifiers and auth["edit_paths"].get(slice_id), "Slice has no authorized findings or paths")
    findings = review.get("findings") if isinstance(review, dict) else None
    workflow.require(isinstance(findings, list), "Invalid repository review findings")
    by_id = {}
    for finding in findings:
        workflow.require(isinstance(finding, dict) and isinstance(finding.get("id"), str)
                         and finding["id"] not in by_id, "Invalid repository review finding")
        by_id[finding["id"]] = finding
    workflow.require(set(identifiers) <= set(by_id), "Authorized repo finding is missing")
    binding = {"run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
               "author_agent_id": checkpoint_record["author_agent_id"],
               "checkpoint": {"path": str(checkpoint_path), "sha256": checkpoint_sha},
               "authorization": {"path": checkpoint_record["authorization_path"],
                                 "sha256": checkpoint_record["authorization_sha256"]},
               "review": {"path": auth["review_path"], "sha256": auth["review_sha256"]},
               "allowed_paths": auth["edit_paths"][slice_id], "findings": [by_id[item] for item in identifiers]}
    return "SHIP_SLICE_REPO_REVIEW=" + json.dumps(binding, sort_keys=True, separators=(",", ":")) + "\n"


def prepare(contract_path, repo, slice_id, host, *, workflow, journal, allow_pending=False):
    """Prepare a bound handoff; pending edits require rejoining their existing operation."""
    contract = Path(contract_path)
    prepared = checkpoint.publish(contract, repo, slice_id, workflow=workflow, journal=journal)
    if prepared["status"] != "ready" and not (allow_pending and prepared["status"] == "pending-edits"):
        return prepared
    value = workflow.contract(str(contract))
    record = prepared["record"]
    auth = authorization.verify_historical(contract, repo, record["authorization_path"], record["authorization_sha256"],
                                            workflow=workflow)
    if record["mode"] != "repair":
        return {**prepared, "status": "dependency-recheck"}
    directory = contract.parent / repo / "slices" / slice_id
    history = workflow.history(directory, value)
    workflow.require(history and history[0][2].get("author_agent_id") == record["author_agent_id"],
                     "Slice author differs from the original author")
    original_id = history[0][2].get("implementation_phase_id")
    workflow.require(isinstance(original_id, str), "Slice original author operation is missing")
    agent.operation_journal.validate_identifier(original_id)
    operations = contract.parent / "operations"
    original = agent.load_task(operations, original_id, check_live_role=False)
    workflow.require(original.get("role") == "implementer" and original.get("host") == host,
                     "Slice original author operation differs")
    end_path = contract.parent / "telemetry" / (original_id + "-end.json")
    workflow.guard_path(end_path, value)
    end = workflow.guarded_load(end_path, value)
    observed = agent.inspect(operations, original_id, recorded_end=end)
    workflow.require(end.get("status") == "passed" and end.get("agent_id") == record["author_agent_id"]
                     and observed.get("status") in {"result", "recovered-result"}
                     and observed.get("agent", {}).get("status") == "completed"
                     and observed["agent"].get("session_id") == record["author_agent_id"],
                     "Slice original author result is unavailable")
    review = workflow.guarded_load(auth["review_path"], value)
    workflow.require(workflow.guarded_sha(auth["review_path"], value) == auth["review_sha256"],
                     "Repository review changed before dispatch")
    prompt = bound_prompt(value, repo, slice_id, prepared["path"], prepared["sha256"], record, auth, review,
                          workflow=workflow)
    again = checkpoint.publish(contract, repo, slice_id, workflow=workflow, journal=journal)
    if (again.get("status") == "pending-edits" and prepared.get("status") == "ready"
            and {key: item for key, item in again.items() if key != "status"}
            == {key: item for key, item in prepared.items() if key != "status"}):
        return {"status": "running", "reason": "Integration source changed during checkpoint inspection"}
    workflow.require(again == prepared, "Slice integration checkpoint changed before dispatch")
    return {**prepared, "session_id": record["author_agent_id"], "original_phase_id": original_id,
            "role_sha256": original["role_sha256"], "prompt_prefix": prompt}


def close_technical_failure(project, contract, value, repo, slice_id, phase_id, prepared, observed, *, implementation,
                            require_reconciliation=False):
    """Record an unsubmitted failure and preserve any scope-confirmed partial work."""
    workflow, journal, phase = implementation.workflow, implementation.journal, implementation.phase
    operations = contract.parent / "operations"
    start_path = contract.parent / "telemetry" / (phase_id + "-start.json")
    task_path = contract.parent / "tasks" / (phase_id + ".json")
    author_dir = contract.parent / repo / "slices" / slice_id / "repo-review-repair" / phase_id
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    implementation.runtime.guard(contract, [start_path, task_path, author_dir, *(Path(item["path"]) for item in locks)])
    deadline = journal.autonomous_deadline(str(contract))
    held = journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None)
    try:
        start = workflow.guarded_load(start_path, value)
        before = start.get("repair_source", {}).get("manifest")
        workflow.require(isinstance(before, dict) and isinstance(before.get("files"), dict),
                         "Integration failure lacks its source observation")
        previous = workflow.guarded_load(prepared["record"]["previous_state_path"], value)
        current = workflow.state.capture(value["repo_paths"][repo], sorted(before["files"]), previous.get("excludes", []),
                                         workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
        changed = not workflow.state.same_source(before, current, workflow.repo_read_excludes(value, repo))
        reconciliation_ref = None
        inventory = start.get("slice_integration_inventory")
        git_observation = start.get("slice_git_integration_inventory")
        if inventory is not None:
            full = reconciliation.verify_observation(inventory, value, repo, slice_id, phase_id,
                workflow.guarded_sha(contract, value), prepared["sha256"], workflow=workflow)
            observed_full = workflow.capture_non_git_inventory(value, repo)
            tracked = workflow.scope_input(workflow.guarded_load(task_path, value)["touched"], value)
            names = workflow.source_names(value, repo)
            unregistered = names.changed(full, observed_full, missing=workflow.state.MISSING) - names.keys(tracked)
            if unregistered:
                # Confirm paths already prepared by this author before classifying the remaining changes.
                scope_error = None
                try:
                    implementation.artifact_helper(project, "--task", task_path, "scope-check")
                except ValueError as error:
                    scope_error = error
                tracked = workflow.scope_input(workflow.guarded_load(task_path, value)["touched"], value)
                unregistered = names.changed(full, observed_full, missing=workflow.state.MISSING) - names.keys(tracked)
                if not unregistered and scope_error is not None:
                    raise scope_error
                current = workflow.state.capture(value["repo_paths"][repo], sorted(set(before["files"]) | set(tracked)),
                    previous.get("excludes", []), workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
                changed = not workflow.state.same_source(before, current, workflow.repo_read_excludes(value, repo))
            if unregistered:
                observed_agent = observed.get("agent")
                author = observed_agent.get("session_id") if isinstance(observed_agent, dict) else observed.get("session_id")
                workflow.require(author == prepared["record"]["author_agent_id"],
                                 "Unregistered integration author was not observed")
                report = json.loads(implementation.artifact_helper(project, "--task", task_path, "scope-check", "--reconcile"))
                workflow.require(workflow.state.same_source(observed_full, report["source"],
                                                            workflow.repo_read_excludes(value, repo)),
                                 "Integration source changed during reconciliation")
                auth = authorization.verify_historical(contract, repo, prepared["record"]["authorization_path"],
                                                       prepared["record"]["authorization_sha256"], workflow=workflow)
                checked = reconciliation.verify_phase_report(contract, value, repo, slice_id, phase_id,
                                                               start_path, task_path, auth, report, workflow=workflow)
                workflow.require(names.keys(checked["paths"]) == unregistered,
                                 "Integration reconciliation changed during observation")
                report_path = author_dir / "reconciliation.json"
                record = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
                          "phase_id": phase_id, **checked, "report": report}
                implementation.publish_once(contract, report_path, record)
                reconciliation_ref = {"path": str(report_path), "sha256": workflow.guarded_sha(report_path, value)}
        elif git_observation is not None:
            full = git_inventory.verify_observation(git_observation, value, repo, slice_id, phase_id, contract,
                                                    prepared["sha256"], workflow=workflow)
            observed_full = git_inventory.capture(value, repo, workflow=workflow)
            tracked = workflow.scope_input(workflow.guarded_load(task_path, value)["touched"], value)
            names = workflow.source_names(value, repo)
            unregistered = names.changed(full, observed_full, missing=workflow.state.MISSING) - names.keys(tracked)
            if unregistered:
                observed_agent = observed.get("agent")
                author = observed_agent.get("session_id") if isinstance(observed_agent, dict) else observed.get("session_id")
                workflow.require(author == prepared["record"]["author_agent_id"],
                                 "Unregistered Git author was not observed")
                scope_error = None
                try:
                    implementation.artifact_helper(project, "--task", task_path, "scope-check")
                except ValueError as error:
                    scope_error = error
                tracked = workflow.scope_input(workflow.guarded_load(task_path, value)["touched"], value)
                unregistered = names.changed(full, observed_full, missing=workflow.state.MISSING) - names.keys(tracked)
                if not unregistered and scope_error is not None:
                    raise scope_error
                current = workflow.state.capture(value["repo_paths"][repo], sorted(set(before["files"]) | set(tracked)),
                    previous.get("excludes", []), workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
                changed = not workflow.state.same_source(before, current, workflow.repo_read_excludes(value, repo))
            if unregistered:
                report = {"schema_version": 1, "unowned_paths": sorted(unregistered), "source": observed_full,
                          "genesis": git_observation["genesis"]}
                auth = authorization.verify_historical(contract, repo, prepared["record"]["authorization_path"],
                                                       prepared["record"]["authorization_sha256"], workflow=workflow)
                checked = git_inventory.verify_phase_report(contract, value, repo, slice_id, phase_id,
                                                              start_path, task_path, auth, report, workflow=workflow)
                report_path = author_dir / "reconciliation.json"
                record = {"schema_version": 1, "kind": "git-scope-v1", "run_id": value["run_id"], "repo": repo,
                          "slice_id": slice_id, "phase_id": phase_id, **checked, "report": report}
                implementation.publish_once(contract, report_path, record)
                reconciliation_ref = {"path": str(report_path), "sha256": workflow.guarded_sha(report_path, value)}
        if require_reconciliation:
            workflow.require(reconciliation_ref is not None, "Completed integration lacks a verified scope reconciliation")
        partial_path = None
        if changed or reconciliation_ref is not None:
            observed_agent = observed.get("agent")
            author = observed_agent.get("session_id") if isinstance(observed_agent, dict) else observed.get("session_id")
            workflow.require(author == prepared["record"]["author_agent_id"],
                             "Partial integration author was not observed")
            output = (None if reconciliation_ref is not None else
                      implementation.artifact_helper(project, "--task", task_path, "scope-check"))
            partial_path = author_dir / "partial-checkpoint.json"
            record = retry.partial_checkpoint(value, repo, slice_id, phase_id, start_path, task_path, current, output,
                                              workflow=workflow, reconciliation=reconciliation_ref)
            if phase.artifact_exists(partial_path):
                saved = workflow.guarded_load(partial_path, value)
                record["at"] = saved.get("at") if isinstance(saved, dict) else None
            implementation.publish_once(contract, partial_path, record)
        recorded = phase.finish(project, contract, phase_id, status="blocked",
                                checkpoint_path=str(partial_path) if partial_path else None)
        workflow.require(recorded.get("status") == "recorded", "Integration failure observation is incomplete")
        ended = recorded["phase"].get("repair_source", {}).get("manifest")
        workflow.require(isinstance(ended, dict), "Partial integration source observation is missing")
        reconciliation.match_scoped(ended, current, workflow.source_names(value, repo), workflow=workflow)
        if inventory is not None:
            latest = workflow.capture_non_git_inventory(value, repo)
            workflow.require(workflow.state.same_source(observed_full, latest, workflow.repo_read_excludes(value, repo)),
                             "Integration source changed while closing the failed attempt")
        elif git_observation is not None:
            latest = git_inventory.capture(value, repo, workflow=workflow)
            workflow.require(workflow.state.same_source(observed_full, latest, workflow.repo_read_excludes(value, repo)),
                             "Git source changed while closing the failed attempt")
        if reconciliation_ref is not None:
            reconciliation.match_scoped(report["source"], ended, workflow.source_names(value, repo), workflow=workflow)
            workflow.require(workflow.state.same_source(report["source"], latest, workflow.repo_read_excludes(value, repo)),
                             "Integration source changed while closing reconciliation")
    finally:
        for descriptor in reversed(held):
            os.close(descriptor)


def advance(project_root, contract_path, repo, slice_id, host, executable, *, verify_models=True):
    """Start or rejoin the original author; a result is not yet a certified repair."""
    implementation = load("autonomous_implementation")
    workflow, journal, phase, runtime = (implementation.workflow, implementation.journal,
                                         implementation.phase, implementation.runtime)
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Slice integration needs absolute project and contract paths")
    if host not in {"codex", "claude"} or not Path(executable).is_absolute():
        raise ValueError("Slice integration needs a supported host and absolute executable")
    prepared = prepare(contract, repo, slice_id, host, workflow=workflow, journal=journal)
    if prepared["status"] not in {"ready", "pending-edits"}:
        return prepared
    operations = contract.parent / "operations"
    value = workflow.contract(str(contract))
    technical_limit = value["autonomy"]["technical_retries"]
    scope_limit = value["autonomy"].get("scope_reconciliation_retries", 0)
    limit = technical_limit + scope_limit
    counts = {"technical_used": 0, "scope_used": 0}
    identifier = None
    for attempt in range(limit + 1):
        identifier = retry.identifier(prepared["sha256"], attempt)
        prior_end = contract.parent / "telemetry" / (identifier + "-end.json")
        preintent = load("slice_repo_preintent")
        marker, *_ = preintent.paths(contract, identifier)
        runtime.guard(contract, [prior_end, marker])
        if phase.artifact_exists(marker):
            try:
                preintent.validate(contract, value, repo, slice_id, identifier, prepared["path"], prepared["sha256"],
                                   workflow=workflow, journal=journal, agent=agent)
            except BlockingIOError:
                return {"status": "running", "phase_id": identifier}
            try:
                retry.validate_chain(contract, value, repo, slice_id, Path(prepared["path"]), prepared["sha256"],
                                     prepared["record"], attempt + 1, datetime.now(timezone.utc).isoformat(),
                                     workflow=workflow, details=counts)
            except ValueError as error:
                return {"status": "blocked", "phase_id": identifier, "reason": str(error)}
            if attempt == limit:
                return {"status": "blocked", "phase_id": identifier, "reason": "Slice repo repair retries exhausted",
                        "technical_retries_used": counts["technical_used"], "technical_retries_limit": technical_limit,
                        "scope_reconciliation_retries_used": counts["scope_used"], "scope_reconciliation_retries_limit": scope_limit}
            continue
        if not phase.artifact_exists(prior_end):
            if workflow.guarded_exists(operations, value):
                base = retry.identifier(prepared["sha256"], 0)
                for name in workflow.guarded_names(operations, value):
                    later = re.match(re.escape(base) + r"-retry-([1-9][0-9]*)(?:-|\.)", name)
                    if later and int(later.group(1)) > attempt:
                        raise ValueError("Slice repo repair retry history has a missing earlier boundary")
            break
        prior = journal.read(prior_end)[0]
        if prior.get("status") == "passed":
            break
        try:
            retry.validate_chain(contract, value, repo, slice_id, Path(prepared["path"]), prepared["sha256"],
                                 prepared["record"], attempt + 1, datetime.now(timezone.utc).isoformat(), workflow=workflow,
                                 details=counts)
        except ValueError as error:
            return {"status": "blocked", "phase_id": identifier, "reason": str(error)}
        if attempt == limit:
            return {"status": "blocked", "phase_id": identifier, "reason": "Slice repo repair retries exhausted",
                    "technical_retries_used": counts["technical_used"], "technical_retries_limit": technical_limit,
                    "scope_reconciliation_retries_used": counts["scope_used"], "scope_reconciliation_retries_limit": scope_limit}
    if attempt and prepared["status"] == "pending-edits":
        prepared = prepare(contract, repo, slice_id, host, workflow=workflow, journal=journal, allow_pending=True)
    operation = operations / (identifier + "-task.json")
    end = contract.parent / "telemetry" / (identifier + "-end.json")
    reserved = reservation.pending(contract, repo, workflow=workflow)
    workflow.require(reserved is not None, "Slice repo repair reservation is missing")
    writers = [item for item in reserved["authorization"]["execution_order"] if item in reserved["authorization"]["edit_paths"]]
    final_context = (final_refresh.context(contract, value, repo, slice_id, identifier, prepared["record"],
                                           prepared["path"], prepared["sha256"], reserved, workflow=workflow)
                     if len(writers) > 1 and writers[-1] == slice_id else None)
    runtime.guard(contract, [project, Path(executable), operations, operation, end])
    if phase.artifact_exists(operation):
        task = agent.load_task(operations, identifier, check_live_role=False)
        workflow.require(task.get("session_id") == prepared["record"]["author_agent_id"] and task.get("host") == host,
                         "Integration operation has a different author or host")
        start = journal.read(Path(task["phase_start_path"]))[0]
        declaration = journal.read(operations / (identifier + "-dispatch.json"))[0]
        agent.validate_dispatch(task, declaration, start)
        boundary = journal.read(end)[0] if phase.artifact_exists(end) else None
        observed = agent.inspect(operations, identifier, recorded_end=boundary)
        if observed.get("status") == "absent" and (prepared["status"] == "ready" or attempt > 0):
            workflow.require(task.get("prompt", "").startswith(prepared["prompt_prefix"]),
                             "Integration dispatch differs from its findings")
            diagnostic = operations / (identifier + "-worker-stderr")
            runtime.guard(contract, [diagnostic])
            if phase.artifact_exists(diagnostic):
                with journal.open_regular(diagnostic) as handle:
                    error = handle.read().decode("utf-8", errors="replace")
                if error:
                    try:
                        load("slice_repo_preintent").record(contract, value, repo, slice_id, identifier,
                            prepared["path"], prepared["sha256"], workflow=workflow, journal=journal, agent=agent)
                    except (ValueError, OSError) as exc:
                        return {"status": "blocked", "phase_id": identifier,
                                "reason": "Slice repo repair source could not be reconciled: " + str(exc),
                                "diagnostic_path": str(diagnostic)}
                    return {"status": "running", "phase_id": identifier}
            try:
                worker = agent.start(operations, identifier)
            except ValueError:
                marker, *_ = load("slice_repo_preintent").paths(contract, identifier)
                if phase.artifact_exists(marker):
                    return {"status": "running", "phase_id": identifier}
                raise
            if worker:
                threading.Thread(target=worker.wait, daemon=True).start()
            return {"status": "running", "phase_id": identifier, "worker_pid": worker.pid if worker else None}
        if observed.get("status") == "absent":
            return {"status": "blocked", "phase_id": identifier,
                    "reason": "Partial integration edits have no running author operation"}
        if observed.get("status") in {"running", "uncertain"}:
            return {"status": observed["status"], "phase_id": identifier}
        if (observed.get("status") not in {"result", "recovered-result"}
                or observed.get("agent", {}).get("status") != "completed"):
            technical = retry.failure(observed, operations, identifier)
            if technical is not None and boundary is None:
                try:
                    close_technical_failure(project, contract, value, repo, slice_id, identifier, prepared, observed,
                                            implementation=implementation)
                except (ValueError, KeyError, TypeError, OSError) as error:
                    return {"status": "blocked", "phase_id": identifier, "reason": str(error), "failure": technical}
                if counts["technical_used"] < technical_limit:
                    return {"status": "running", "phase_id": identifier, "reason": "Retrying an unsubmitted technical failure"}
                return {"status": "blocked", "phase_id": identifier, "reason": "Slice repo repair technical retries exhausted",
                        "technical_retries_used": counts["technical_used"], "technical_retries_limit": technical_limit, "failure": technical}
            return {"status": "blocked", "phase_id": identifier,
                    "reason": "Integration author operation did not complete", "observation": observed}
        value = workflow.contract(str(contract))
        author_dir = contract.parent / repo / "slices" / slice_id / "repo-review-repair" / identifier
        evidence, task_path = author_dir / "evidence", contract.parent / "tasks" / (identifier + ".json")
        rounds = author_dir / "round"
        handoff_path = author_dir / "handoff.json"
        runtime.guard(contract, [author_dir, evidence, task_path, handoff_path])
        review = None
        try:
            agent.require_phase_status(observed, "passed")
            handoff = response.decode(observed["agent"]["result"])
            workflow.require(handoff.get("status") == "done", handoff.get("reason", "Integration author did not complete"))
            auth = authorization.verify_historical(contract, repo, prepared["record"]["authorization_path"],
                                                   prepared["record"]["authorization_sha256"], workflow=workflow)
            review = workflow.guarded_load(auth["review_path"], value)
            applied, draft, matrix = response.handoff_paths(handoff, evidence, rounds, review["round"])
            runtime.guard(contract, [applied, draft, *([matrix] if matrix else [])])
            implementation.artifact_helper(project, "--task", task_path, "scope-check")
            tracked = workflow.scope_input(workflow.guarded_load(task_path, value)["touched"], value)
            names = workflow.source_names(value, repo)
            if start.get("slice_integration_inventory") is not None:
                full_before = reconciliation.verify_observation(start["slice_integration_inventory"], value, repo, slice_id,
                    identifier, workflow.guarded_sha(contract, value), prepared["sha256"], workflow=workflow)
                full_current = workflow.capture_non_git_inventory(value, repo)
            elif start.get("slice_git_integration_inventory") is not None:
                full_before = git_inventory.verify_observation(start["slice_git_integration_inventory"], value, repo, slice_id,
                    identifier, contract, prepared["sha256"], workflow=workflow)
                full_current = git_inventory.capture(value, repo, workflow=workflow)
            else:
                full_before = full_current = None
            if full_before is not None:
                unregistered = names.changed(full_before, full_current, missing=workflow.state.MISSING) - names.keys(tracked)
                workflow.require(not unregistered, "Integration repair has unregistered changes requiring reconciliation")
            start_source = workflow.manifest(value, repo, prepared["record"]["start_manifest"])
            previous = workflow.guarded_load(prepared["record"]["previous_state_path"], value)
            artifact_task = workflow.guarded_load(task_path, value)
            touched = workflow.scope_input(artifact_task["touched"], value)
            observed_source = workflow.state.capture(value["repo_paths"][repo], sorted(set(start_source["files"]) | set(touched)),
                previous.get("excludes", []), workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
            repo_findings.validate(value, repo, slice_id, auth, applied, observed_source, workflow=workflow)
            final_applied = None
            if final_context is not None:
                final_applied = final_refresh.applied_path(handoff, final_context, review["round"])
                runtime.guard(contract, [final_applied])
                repo_findings.validate(value, repo, slice_id, auth, final_applied, observed_source,
                                       workflow=workflow, final_refresh=True)
            expected_handoff = response.checkpoint(identifier, observed["agent"]["session_id"], applied, draft, task_path,
                                                    matrix, hash_file=journal.file_sha256, repo_applied=final_applied)
            implementation.publish_once(contract, handoff_path, expected_handoff)
        except (ValueError, KeyError, TypeError, OSError) as error:
            if boundary is None:
                technical = retry.failure(observed, operations, identifier)
                if technical is not None:
                    try:
                        close_technical_failure(project, contract, value, repo, slice_id, identifier, prepared, observed,
                                                implementation=implementation)
                    except (ValueError, KeyError, TypeError, OSError) as recovery_error:
                        return {"status": "blocked", "phase_id": identifier, "reason": str(recovery_error), "failure": technical}
                    if counts["technical_used"] < technical_limit:
                        return {"status": "running", "phase_id": identifier, "reason": "Retrying an unsubmitted technical failure"}
                    return {"status": "blocked", "phase_id": identifier, "reason": "Slice repo repair technical retries exhausted",
                            "technical_retries_used": counts["technical_used"], "technical_retries_limit": technical_limit, "failure": technical}
                if isinstance(review, dict) and retry.failure_category(observed, operations, identifier, {}, evidence, rounds,
                                          review["round"]) == "scope-reconciliation":
                    try:
                        close_technical_failure(project, contract, value, repo, slice_id, identifier, prepared, observed,
                                                implementation=implementation, require_reconciliation=True)
                    except (ValueError, KeyError, TypeError, OSError) as recovery_error:
                        return {"status": "blocked", "phase_id": identifier, "reason": str(recovery_error)}
                    if counts["scope_used"] < scope_limit:
                        return {"status": "running", "phase_id": identifier, "reason": "Retrying scope reconciliation"}
                    return {"status": "blocked", "phase_id": identifier, "reason": "Slice repo repair scope retries exhausted"}
                phase.finish(project, contract, identifier, status="blocked")
            return {"status": "blocked", "phase_id": identifier,
                    "reason": agent.reported_blocker_reason(observed) or str(error)}
        recorded = phase.finish(project, contract, identifier, status="passed", checkpoint_path=str(handoff_path))
        if recorded["status"] != "recorded":
            return {"status": recorded["status"], "phase_id": identifier}
        capsule = evidence / "capsules" / (identifier + ".json")
        implementation.artifact_helper(project, "--task", task_path, "capsule", draft,
                                       "--agent-id", prepared["record"]["author_agent_id"], "--out", capsule)
        artifact_task = workflow.guarded_load(task_path, value)
        touched = workflow.scope_input(artifact_task["touched"], value)
        previous = workflow.guarded_load(prepared["record"]["previous_state_path"], value)
        start_source = workflow.manifest(value, repo, prepared["record"]["start_manifest"])
        source_scope = sorted(set(touched) | set(start_source["files"]))
        captured = workflow.state.capture(value["repo_paths"][repo], source_scope, previous.get("excludes", []),
                                          workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
        source, request_path = author_dir / "source.json", author_dir / "transition-request.json"
        implementation.publish_once(contract, source, captured)
        request = {"status": "edited-unverified", "action": "integration-fix", "source_manifest": str(source),
                   "base_manifest": previous["base_manifest"], "touched": touched, "repair_phase_id": identifier,
                   "integration_path": prepared["path"], "slice_repo_repair_task_path": str(task_path),
                   "slice_repo_repair_capsule_path": str(capsule), "slice_repo_repair_applied_path": str(applied)}
        if final_context is not None:
            request.update(repo_final_refresh_task_path=final_context["task_path"],
                           repo_final_refresh_applied_path=str(final_applied))
        if matrix is not None:
            request["matrix_path"] = str(matrix)
        implementation.publish_once(contract, request_path, request)
        events = workflow.history(contract.parent / repo / "slices" / slice_id, value)
        workflow.require(events and str(events[-1][1]) == prepared["record"]["previous_state_path"],
                         "Slice state changed before integration submission")
        out = contract.parent / repo / "slices" / slice_id / ("state-" + str(len(events) + 1) + ".json")
        implementation.review.helper(project, "slice-transition", "--contract", contract, "--repo", repo,
                                     "--slice", slice_id, "--schedule", value["slice_schedules"][repo]["path"],
                                     "--file", request_path, "--out", out)
        return {"status": "edited-unverified", "phase_id": identifier, "state_path": str(out)}
    if prepared["status"] == "pending-edits" and not attempt:
        return {"status": "blocked", "phase_id": identifier,
                "reason": "Partial integration edits have no recorded author operation"}
    value = workflow.contract(str(contract))
    history = workflow.history(contract.parent / repo / "slices" / slice_id, value)
    original_path = history[0][2].get("implementation_task_path")
    workflow.require(isinstance(original_path, str), "Slice original task is missing")
    original = workflow.guarded_load(original_path, value)
    directory = contract.parent / repo / "slices" / slice_id / "repo-review-repair" / identifier
    evidence, rounds = directory / "evidence", directory / "round"
    source_scope = directory / "source-scope.json"
    task_path = contract.parent / "tasks" / (identifier + ".json")
    runtime.guard(contract, [original_path, directory, evidence, rounds, source_scope, task_path])
    auth = authorization.verify_historical(contract, repo, prepared["record"]["authorization_path"],
        prepared["record"]["authorization_sha256"], workflow=workflow)
    source = workflow.manifest(value, repo, prepared["record"]["start_manifest"])
    with workflow.state.open_directory(directory, create=True):
        pass
    implementation.publish_once(contract, source_scope, sorted(source["files"]))
    if not phase.artifact_exists(task_path):
        implementation.artifact_helper(project, "init-task", "--contract", contract, "--repo", repo,
            "--touched", original["touched"], "--baseline", original["baseline_dir"], "--evidence-dir", evidence,
            "--out", task_path, "--slice", slice_id, "--schedule", value["slice_schedules"][repo]["path"],
            "--slice-phase-id", identifier, "--findings", auth["review_path"], "--round-dir", rounds,
            "--integration-checkpoint", prepared["path"], "--source-scope", source_scope)
    expected = {**original, "slice_author_phase_id": identifier, "evidence_dir": str(evidence),
                "findings": str(workflow.guarded_resolve(auth["review_path"], value)), "round_dir": str(rounds),
                "source_scope": str(source_scope),
                "integration_checkpoint_path": prepared["path"], "integration_checkpoint_sha256": prepared["sha256"]}
    workflow.require(workflow.guarded_load(task_path, value) == expected, "Integration task differs from the original slice")
    if final_context is not None:
        final_scope = Path(final_context["source_scope_path"])
        implementation.publish_once(contract, final_scope, sorted(source["files"]))
        final_task = Path(final_context["task_path"])
        if not phase.artifact_exists(final_task):
            implementation.artifact_helper(project, "init-task", "--contract", contract, "--repo", repo,
                "--touched", original["touched"], "--baseline", original["baseline_dir"],
                "--evidence-dir", final_context["evidence_dir"], "--out", final_task, "--slice", slice_id,
                "--schedule", value["slice_schedules"][repo]["path"], "--slice-phase-id", identifier,
                "--findings", auth["review_path"], "--round-dir", final_context["round_dir"],
                "--integration-checkpoint", prepared["path"], "--integration-final-refresh", "--source-scope", final_scope)
        expected_final = {**original, "slice_author_phase_id": identifier, "repo_refresh_phase_id": identifier,
            "repo_refresh_all": True, "evidence_dir": final_context["evidence_dir"],
            "findings": str(workflow.guarded_resolve(auth["review_path"], value)), "round_dir": final_context["round_dir"],
            "integration_checkpoint_path": prepared["path"], "integration_checkpoint_sha256": prepared["sha256"],
            "source_scope": str(final_scope)}
        workflow.require(workflow.guarded_load(final_task, value) == expected_final,
                         "Final repo refresh task differs from its approved scope")
    role_path = project / (".codex/agents/implementer.toml" if host == "codex" else ".claude/agents/implementer.md")
    runtime.guard(contract, [role_path])
    workflow.require(workflow.guarded_sha(role_path, value) == prepared["role_sha256"],
                     "Integration role differs from the original author")
    if verify_models:
        implementation.review.ensure_models(project, contract, host)
    previous = workflow.guarded_load(prepared["record"]["previous_state_path"], value)
    fields = {"slice_id": slice_id, "action": "integration-fix", "agent_id": prepared["session_id"],
              "round": previous["latest_review_round"], "previous_state_path": prepared["record"]["previous_state_path"],
              "previous_state_sha256": prepared["record"]["previous_state_sha256"],
              "integration_checkpoint_path": prepared["path"], "integration_checkpoint_sha256": prepared["sha256"]}
    prompt = (prepared["prompt_prefix"] + "Use the assigned task " + str(task_path) +
              " to repair only the assigned findings and paths. Preserve existing baselines and unrelated work. "
              "Record actual evidence for each assigned finding, mark other findings skipped, and return absolute applied "
              "and capsule draft paths with the status as JSON. "
              "Invoke every workflow helper alone from the project root.\n" +
              "SHIP_USAGE=" + json.dumps({"run_dir": str(contract.parent), "phase_id": identifier}, separators=(",", ":")) + "\n")
    if attempt:
        prior = retry.boundary_path(contract, retry.identifier(prepared["sha256"], attempt - 1), value, workflow=workflow)
        marker = retry.common.reference_marker({"path": str(prior), "sha256": workflow.guarded_sha(prior, value)})
        prompt += "Read the previous technical failure and continue the assigned work.\n" + marker + "\n"
        pending, recognized = retry.verified_paths(contract, value, repo, slice_id, Path(prepared["path"]), prepared["sha256"],
            prepared["record"], attempt, datetime.now(timezone.utc).isoformat(), workflow=workflow)
        pending = sorted(workflow.source_names(value, repo).keys(pending) - workflow.source_names(value, repo).keys(recognized))
        if pending:
            prompt += ("Inspect each recorded unregistered change and the preserved initial baseline. Use adopt-edit "
                       "only for work you recognize as necessary; preserve unfamiliar work and report a blocker.\n" +
                       reconciliation.prompt_marker(pending) + "\n")
    if final_context is not None:
        prompt += ("After your edits, use the verification-only task to recheck every original repo finding against "
                   "the final source. Return its applied artifact as repo_final_applied.\n" +
                   final_refresh.prompt_marker(final_context) + "\n")
    try:
        worker = phase.start(project, contract, identifier, "review-fix", repo, host, str(executable), prompt,
                             session_id=prepared["session_id"], phase_fields=fields)
    except ValueError:
        marker, *_ = load("slice_repo_preintent").paths(contract, identifier)
        if phase.artifact_exists(marker):
            return {"status": "running", "phase_id": identifier}
        raise
    return {"status": "running", "phase_id": identifier, "worker_pid": worker["worker_pid"]}
