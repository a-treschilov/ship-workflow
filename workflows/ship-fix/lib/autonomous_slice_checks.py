"""Run declared pre-review checks for a slice through a journaled worker."""

import importlib.util
import json
import re
from pathlib import Path
import sys
import threading


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_slice_checks_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def integration_checkpoint(contract, value, repo, slice_id, path, digest):
    saved = workflow.guarded_load(path, value)
    authority = workflow.guarded_load(saved["authorization_path"], value)
    if authority.get("kind") == "autonomous-slice-failed-check-v2":
        return load("slice_failed_check_checkpoint").verify_current(contract, repo, slice_id, path, digest)
    module = "slice_plan_gap_checkpoint" if authority.get("kind") == "autonomous-slice-plan-gap-v1" else "slice_repo_repair_checkpoint"
    return load(module).verify_current(contract, repo, slice_id, path, digest, workflow=workflow)


review = load("autonomous_review")
workflow = review.workflow
phase = review.phase
journal = review.journal
runtime = phase.agent_operation.runtime_access
preintent_retry = load("preflight_preintent_retry")
RUNNER = ".agents/workflows/ship-fix/scripts/ship_run_checks.py"


def parameters(contract, value, repo, slice_id, previous, state_hash, attempt=0):
    if type(attempt) is not int or attempt < 0:
        raise ValueError("Invalid slice check attempt")
    identifier = "auto-slice-pre-review-" + state_hash
    if attempt:
        identifier += "-retry-" + str(attempt)
    out_dir = contract.parent / "pre-review" / repo / identifier
    scope = contract.parent / "tasks" / (identifier + "-scope.json")
    schedule = value["slice_schedules"][repo]["path"]
    argv = [sys.executable, "-I", "-B", RUNNER, "checks", "--contract", str(contract), "--repo", repo,
            "--scope", str(scope), "--out-dir", str(out_dir), "--group", "pre_review_checks",
            "--slice", slice_id, "--schedule", schedule]
    if value.get("autonomy") is not None and any(item.get("kind") == "static" for item in value["pre_review_checks"][repo]):
        argv += ["--empirical-only"]
    if previous.get("deliverable_manifest_path"):
        argv += ["--deliverable-manifest", previous["deliverable_manifest_path"]]
    argv += ["--format", "json"]
    return identifier, out_dir, scope, argv


def preflight(contract_path, identifier, argv, cwd, stdin, locks):
    """Recheck the slice state and its exact command after acquiring repository locks."""
    contract = Path(contract_path)
    task_path = contract.parent / "operations" / (identifier + "-gate-task.json")
    runtime.guard(contract, [task_path, Path(cwd), Path(cwd) / RUNNER])
    task, _ = journal.read(task_path)
    if (not isinstance(task, dict) or task.get("schema_version") != 1 or task.get("id") != identifier
            or task.get("contract_path") != str(contract) or task.get("cwd") != cwd
            or task.get("argv") != argv or task.get("locks") != locks or stdin is not None):
        raise ValueError("Slice check task differs from the locked operation")
    value = workflow.contract(str(contract))
    if workflow.guarded_sha(contract, value) != task.get("contract_sha256"):
        raise ValueError("Slice check contract changed")
    repo, slice_id = task.get("repo"), task.get("slice_id")
    if repo not in value["repos"]:
        raise ValueError("Unknown slice check repository")
    workflow.state.relative_path(slice_id)
    events = workflow.history(contract.parent / repo / "slices" / slice_id, value)
    if (not events or str(events[-1][1]) != task.get("state_path")
            or workflow.guarded_sha(events[-1][1], value) != task.get("state_sha256")):
        raise ValueError("Slice check predecessor changed")
    previous = events[-1][2]
    dependency = task.get("integration_path") is not None
    if previous.get("status") not in ({"accepted"} if dependency else {"implemented", "edited-unverified"}):
        raise ValueError("Slice checks require an implemented or repaired slice")
    if dependency:
        path, digest = task.get("integration_path"), task.get("integration_sha256")
        runtime.guard(contract, [Path(path)])
        saved = integration_checkpoint(contract, value, repo, slice_id, path, digest)
        if saved.get("mode") != "dependency-recheck" or saved.get("previous_state_path") != str(events[-1][1]):
            raise ValueError("Slice dependency checkpoint differs from its accepted state")
    workflow.audit_slice_history(str(contract), repo, slice_id, strict=True)
    match = re.fullmatch(r"auto-slice-pre-review-[0-9a-f]{64}-retry-([1-9][0-9]*)", identifier)
    attempt = int(match.group(1)) if match else 0
    if attempt > value.get("autonomy", {}).get("technical_retries", 0):
        raise ValueError("Slice check attempt exceeds the authorized retry limit")
    expected_id, _, scope, expected_argv = parameters(contract, value, repo, slice_id, previous, task["state_sha256"], attempt)
    expected_locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    runtime.guard(contract, [scope, Path(value["repo_paths"][repo]), Path(previous["source_manifest"]),
                             *(Path(item["path"]) for item in expected_locks)])
    if identifier != expected_id or argv != expected_argv or locks != expected_locks:
        raise ValueError("Slice check operation does not match the reviewed contract")
    if workflow.scope_input(scope, value) != previous.get("touched"):
        raise ValueError("Slice check scope changed")
    source_path = saved["start_manifest"] if dependency else previous["source_manifest"]
    source_scope = (sorted(workflow.manifest(value, repo, source_path)["files"])
                    if dependency or previous.get("integration_path") else previous["touched"])
    workflow.fresh(value, repo, source_path, source_scope)


def static_retry_proof(contract, value, repo, slice_id, previous, state_hash, static_ids, *,
                       integration=None, historical_seals=None):
    """Authenticate the independent static results used to authorize a failed-check retry or repair."""
    phase_id = "auto-static-pre-review-" + state_hash
    _, source = load("autonomous_static_checks").slice_source(
        contract, value, repo, slice_id, phase_id, previous, create=False, fresh=historical_seals is None,
        expected_source_path=integration["start_manifest"] if integration else None)
    paths = []
    for check_id in static_ids:
        path = (contract.parent / "static-checks" / repo / phase_id /
                (workflow.state.digest(check_id) + "-evidence.json"))
        runtime.guard(contract, [path])
        if historical_seals is None:
            item = workflow.selected_slice(value, repo, slice_id, value["slice_schedules"][repo]["path"])
            delivery, _ = workflow.deliverable_binding(value, repo, previous.get("deliverable_manifest_path"),
                                                       slice_item=item)
        else:
            delivery = workflow.guarded_load(path, value).get("deliverable_binding")
        paths.extend(load("static_check_proof").validate({**value, "_contract_path": str(contract)}, repo,
            str(path), source, check_id, delivery=delivery, historical_seals=historical_seals))
    return paths


def check_attempt(contract, value, repo, slice_id, state_hash):
    """Retry only a recorded failed probe, never an unsupported or unknown result."""
    limit = value.get("autonomy", {}).get("technical_retries", 0)
    operations = contract.parent / "operations"
    base = "auto-slice-pre-review-" + state_hash
    for attempt in range(limit + 1):
        identifier = base if attempt == 0 else base + "-retry-" + str(attempt)
        task_path = operations / (identifier + "-gate-task.json")
        runtime.guard(contract, [task_path])
        if review.phase.artifact_exists(task_path):
            task, _ = journal.read(task_path)
            events = workflow.history(contract.parent / repo / "slices" / slice_id, value)
            canonical = parameters(contract, value, repo, slice_id, events[-1][2], state_hash, attempt)[-1]
            if isinstance(task, dict) and load("autonomous_gates").historical_static_argv(
                    task.get("argv"), canonical, "--empirical-only"):
                return attempt
        start_path = contract.parent / "telemetry" / (identifier + "-start.json")
        end_path = contract.parent / "telemetry" / (identifier + "-end.json")
        marker, *_ = preintent_retry.paths(contract, identifier)
        runtime.guard(contract, [start_path, end_path, operations, marker])
        if phase.artifact_exists(marker):
            preintent_retry.validate(contract, value, repo, identifier, state_hash, workflow=workflow,
                                     journal=journal, slice_id=slice_id)
            if attempt == limit:
                return attempt
            continue
        if not review.phase.artifact_exists(end_path):
            for directory in (contract.parent / "telemetry", operations):
                runtime.guard(contract, [directory])
                if workflow.guarded_exists(directory, value):
                    for name in workflow.guarded_names(directory, value):
                        match = re.match(re.escape(base) + r"-retry-([1-9][0-9]*)(?:-|\.)", name)
                        if match and int(match.group(1)) > attempt:
                            raise ValueError("Slice check attempt history has a missing earlier boundary")
            return attempt
        start, start_hash = journal.read(start_path)
        end, _ = journal.read(end_path)
        identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                    "phase_id": identifier, "phase": "pre-review", "slice_id": slice_id}
        if (not isinstance(start, dict) or not isinstance(end, dict)
                or any(start.get(key) != expected or end.get(key) != expected for key, expected in identity.items())
                or start.get("event") != "phase-start" or end.get("event") != "phase-end"
                or end.get("start_sha256") != start_hash):
            raise ValueError("Slice check attempt boundaries changed")
        if end.get("status") != "failed" or attempt == limit:
            return attempt
        runtime.guard(contract, [operations / (identifier + suffix) for suffix in
                                 (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr")])
        observed = journal.inspect_current(operations, identifier)
        if observed.get("status") == "running" or observed.get("binding_status") == "unverified":
            return attempt
        intent = observed.get("intent")
        if (not isinstance(intent, dict) or intent.get("policy_contract") != str(contract)
                or intent.get("stdin_sha256") is not None or not isinstance(intent.get("argv"), list)
                or not isinstance(intent.get("cwd"), str) or not isinstance(intent.get("locks"), list)):
            raise ValueError("Slice check attempt lacks its recorded operation")
        preflight(str(contract), identifier, intent["argv"], intent["cwd"], None, intent["locks"])
        if observed.get("status") == "finished":
            if observed.get("result", {}).get("exit_code") != 1:
                return attempt
        elif observed.get("status") == "uncertain" and observed.get("process", {}).get("status") == "exited":
            process = observed["process"]
            if any(journal.file_sha256(operations / (identifier + suffix)) != process.get(key)
                   for suffix, key in (("-stdout", "stdout_sha256"), ("-stderr", "stderr_sha256"))):
                raise ValueError("Slice check attempt output changed")
        else:
            return attempt
        with journal.open_regular(operations / (identifier + "-stdout")) as handle:
            summary = json.load(handle)
        if (not isinstance(summary, dict) or summary.get("command") != "checks"
                or summary.get("status") != "failed" or summary.get("exit_code") != 1):
            return attempt
        repos = summary.get("repos")
        entry = repos.get(repo) if isinstance(repos, dict) and set(repos) == {repo} else None
        checks = entry.get("checks") if isinstance(entry, dict) else None
        declared = {item["id"] for item in value["pre_review_checks"][repo]}
        static_ids = {item["id"] for item in value["pre_review_checks"][repo]
                      if value.get("autonomy") is not None and item.get("kind") == "static"}
        if (not isinstance(entry, dict) or entry.get("group") != "pre_review_checks"
                or not isinstance(checks, dict) or set(checks) != declared
                or not all(isinstance(item, dict) and item.get("selected") is True
                           and item.get("status") in ({"unsupported"} if check_id in static_ids else {"passed", "failed"})
                           for check_id, item in checks.items())
                or not any(item["status"] == "failed" for item in checks.values())):
            return attempt
        if static_ids:
            task_path = operations / (identifier + "-gate-task.json")
            runtime.guard(contract, [task_path])
            task, _ = journal.read(task_path)
            events = workflow.history(contract.parent / repo / "slices" / slice_id, value)
            previous = events[-1][2]
            integration = (integration_checkpoint(contract, value, repo, slice_id,
                task["integration_path"], task["integration_sha256"]) if task.get("integration_path") else None)
            try:
                static_retry_proof(contract, value, repo, slice_id, previous, state_hash, static_ids,
                                   integration=integration)
            except (ValueError, OSError, KeyError):
                return attempt
    raise ValueError("Slice check retry selection failed")


def advance(project_root, contract_path, repo, slice_id, *, integration_path=None):
    retry_budget = {}
    result = _advance(project_root, contract_path, repo, slice_id, integration_path=integration_path,
                      retry_budget=retry_budget)
    return {**retry_budget, **result}


def _advance(project_root, contract_path, repo, slice_id, *, integration_path=None, retry_budget):
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Slice checks require absolute project and contract paths")
    workflow.state.relative_path(slice_id)
    value = workflow.contract(str(contract))
    events = workflow.history(contract.parent / repo / "slices" / slice_id, value)
    if not events or events[-1][2].get("status") not in ({"accepted"} if integration_path else {"implemented", "edited-unverified"}):
        raise ValueError("Slice checks require an implemented or repaired slice")
    workflow.audit_slice_history(str(contract), repo, slice_id, strict=True)
    previous_path, previous = events[-1][1:]
    integration = None
    if integration_path:
        runtime.guard(contract, [Path(integration_path)])
        integration_sha = workflow.guarded_sha(integration_path, value)
        integration = integration_checkpoint(contract, value, repo, slice_id, integration_path, integration_sha)
        if integration.get("mode") != "dependency-recheck" or integration.get("previous_state_path") != str(previous_path):
            raise ValueError("Slice dependency checkpoint differs from its accepted state")
    state_hash = workflow.guarded_sha(previous_path, value)
    try:
        attempt = check_attempt(contract, value, repo, slice_id, state_hash)
    except BlockingIOError:
        return {"status": "running", "reason": "Slice check worker lock is busy"}
    retry_budget.update(technical_retries_used=attempt,
                        technical_retries_limit=value.get("autonomy", {}).get("technical_retries", 0))
    identifier, out_dir, scope, argv = parameters(contract, value, repo, slice_id, previous, state_hash, attempt)
    def refresh_retirement_budget():
        retry_budget.clear()
        try:
            selected = check_attempt(contract, value, repo, slice_id, state_hash)
            limit = value.get("autonomy", {}).get("technical_retries", 0)
            if selected == attempt and attempt < limit:
                raise ValueError("Slice check retirement changed during observation")
            retry_budget.update(technical_retries_used=selected, technical_retries_limit=limit)
        except BlockingIOError:
            retry_budget.clear()
            return {"status": "running", "phase_id": identifier, "reason": "Slice check worker lock is busy"}
        except (OSError, ValueError, TypeError, KeyError) as error:
            retry_budget.clear()
            return {"status": "uncertain", "phase_id": identifier,
                    "reason": "Retry budget requires reconciliation: " + str(error),
                    "reconciliation_required": True, "next_action": "inspect-evidence"}
        return None
    marker, *_ = preintent_retry.paths(contract, identifier)
    runtime.guard(contract, [marker])
    if phase.artifact_exists(marker):
        if (any(item.get("kind") == "static" for item in value["pre_review_checks"][repo])
                and load("autonomous_gates").historical_retirement(contract, identifier, "--empirical-only")):
            retry_budget.clear()
            return {"status": "blocked", "phase_id": identifier,
                    "reason": "Historical static check retry requires reconciliation"}
        error = refresh_retirement_budget()
        if error is not None:
            return error
        if attempt < value.get("autonomy", {}).get("technical_retries", 0):
            return {"status": "running", "phase_id": identifier}
        return {"status": "blocked", "phase_id": identifier, "reason": "Slice check technical retries exhausted",
                "technical_retries_used": attempt,
                "technical_retries_limit": value.get("autonomy", {}).get("technical_retries", 0)}
    operations = contract.parent / "operations"
    task_path = operations / (identifier + "-gate-task.json")
    runtime.guard(contract, [project, operations, task_path, scope, out_dir, Path(previous["source_manifest"])])
    with workflow.state.open_directory(operations, create=True):
        pass
    with workflow.state.open_directory(scope.parent, create=True):
        pass
    review.review.publish_once(scope, previous["touched"])
    source_path = integration["start_manifest"] if integration else previous["source_manifest"]
    source_scope = (sorted(workflow.manifest(value, repo, source_path)["files"])
                    if integration or previous.get("integration_path") else previous["touched"])
    workflow.fresh(value, repo, source_path, source_scope)
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    task = {"schema_version": 1, "id": identifier, "contract_path": str(contract),
            "contract_sha256": workflow.guarded_sha(contract, value), "repo": repo, "slice_id": slice_id,
            "state_path": str(previous_path), "state_sha256": state_hash, "cwd": str(project), "argv": argv, "locks": locks}
    if integration is not None:
        task.update(integration_path=str(integration_path), integration_sha256=integration_sha)
    old = load("autonomous_gates").historical_static_status(contract, task_path, task, "--empirical-only")
    if old is not None:
        retry_budget.clear()
        return old
    review.review.publish_once(task_path, task)
    observation = journal.inspect_current(operations, identifier)
    if observation.get("binding_status") == "unverified":
        return {"status": ("blocked" if observation["status"] == "uncertain" else observation["status"]), "phase_id": identifier,
                "reason": observation["binding_reason"], "observation": observation}
    if observation["status"] == "absent":
        diagnostic = operations / (identifier + "-worker-stderr")
        runtime.guard(contract, [diagnostic])
        if phase.artifact_exists(diagnostic):
            with journal.open_regular(diagnostic) as handle:
                error = handle.read().decode("utf-8", errors="replace")
            if error:
                recorded = preintent_retry.record(contract, value, repo, identifier, state_hash, workflow=workflow,
                                                  journal=journal, slice_id=slice_id)
                if not recorded:
                    retry_budget.clear()
                    return {"status": "running", "phase_id": identifier,
                            "reason": "Observing the slice check worker before retirement"}
                error = refresh_retirement_budget()
                if error is not None:
                    return error
                return {"status": "running", "phase_id": identifier}
        phase.helper(project, contract, identifier, "phase-start", {"phase": "pre-review", "repo": repo, "slice_id": slice_id})
        try:
            worker = journal.start_worker(operations, identifier, argv, project, locks=locks, policy_contract=str(contract))
        except ValueError:
            if phase.artifact_exists(marker):
                error = refresh_retirement_budget()
                if error is not None:
                    return error
                return {"status": "running", "phase_id": identifier}
            raise
        if worker is not None:
            threading.Thread(target=worker.wait, daemon=True).start()
        return {"status": "running", "phase_id": identifier}
    if observation["status"] == "running":
        return {"status": "running", "phase_id": identifier}
    intent = observation.get("intent", {})
    if (intent.get("argv") != argv or intent.get("cwd") != str(project) or intent.get("stdin_sha256") is not None
            or intent.get("locks") != locks or intent.get("policy_contract") != str(contract)):
        raise ValueError("Slice check operation differs from its declared task")
    if observation["status"] == "uncertain" and observation.get("process", {}).get("status") != "exited":
        return {"status": "uncertain", "phase_id": identifier}
    if observation["status"] == "uncertain":
        process = observation["process"]
        for suffix, key in (("-stdout", "stdout_sha256"), ("-stderr", "stderr_sha256")):
            expected = process.get(key)
            if not isinstance(expected, str) or journal.file_sha256(operations / (identifier + suffix)) != expected:
                raise ValueError("Slice check output changed after process-group exit")
    output = operations / (identifier + "-stdout")
    runtime.guard(contract, [output])
    try:
        with journal.open_regular(output) as handle:
            summary = json.load(handle)
    except (OSError, ValueError, UnicodeError):
        summary = None
    result = observation.get("result", {})
    actual_exit = result.get("exit_code") if observation["status"] == "finished" else None
    repos = summary.get("repos") if isinstance(summary, dict) else None
    entry = repos.get(repo) if isinstance(repos, dict) else None
    checks = entry.get("checks") if isinstance(entry, dict) else None
    declared = {item["id"] for item in value["pre_review_checks"][repo]}
    static_ids = {item["id"] for item in value["pre_review_checks"][repo]
                  if value.get("autonomy") is not None and item.get("kind") == "static"}
    valid = (isinstance(summary, dict) and summary.get("command") == "checks"
             and summary.get("status") == ("incomplete" if static_ids else "passed") and summary.get("exit_code") == 0
             and (actual_exit == 0 or observation["status"] == "uncertain")
             and isinstance(repos, dict) and set(repos) == {repo} and isinstance(entry, dict)
             and entry.get("group") == "pre_review_checks" and isinstance(checks, dict) and set(checks) == declared
             and all(isinstance(item, dict) and item.get("selected") is True
                     and item.get("status") == ("unsupported" if check_id in static_ids else "passed")
                     for check_id, item in checks.items()))
    evidence = {}
    if isinstance(checks, dict):
        for check_id, item in checks.items():
            if check_id not in declared or not isinstance(item, dict):
                continue
            reference = item.get("evidence")
            if not isinstance(reference, dict):
                continue
            path = workflow.check_paths.artifact(out_dir, check_id, "-record.json")
            runtime.guard(contract, [path])
            if reference.get("path") != str(path) or not phase.artifact_exists(path):
                valid = False
                continue
            if workflow.guarded_sha(path, value) != reference.get("sha256"):
                raise ValueError("Slice check evidence changed after execution")
            evidence[check_id] = str(path)
    static_phase = "auto-static-pre-review-" + state_hash
    for check_id in static_ids:
        path = contract.parent / "static-checks" / repo / static_phase / (workflow.state.digest(check_id) + "-evidence.json")
        runtime.guard(contract, [path])
        if not phase.artifact_exists(path):
            valid = False
        else:
            evidence[check_id] = str(path)
    valid = valid and set(evidence) == declared
    if valid and static_ids:
        try:
            _, check_source = load("autonomous_static_checks").slice_source(
                contract, value, repo, slice_id, static_phase, previous, create=False,
                expected_source_path=integration["start_manifest"] if integration else None)
            item = workflow.selected_slice(value, repo, slice_id, value["slice_schedules"][repo]["path"])
            binding, _ = workflow.deliverable_binding(value, repo, previous.get("deliverable_manifest_path"), slice_item=item)
            workflow.check_set(value, repo, "pre_review_checks", [evidence[item["id"]]
                               for item in value["pre_review_checks"][repo]], check_source, delivery=binding, slice_id=slice_id)
        except (ValueError, OSError, KeyError):
            valid = False
    phase_status = "passed" if valid else "failed" if isinstance(summary, dict) and summary.get("status") == "failed" else "blocked"
    phase.helper(project, contract, identifier, "phase-end", {"phase": "pre-review", "repo": repo, "slice_id": slice_id,
                 "status": phase_status, "end_reason": "done" if phase_status != "blocked" else "unknown"})
    if not valid:
        limit = value.get("autonomy", {}).get("technical_retries", 0)
        if phase_status == "failed" and attempt < limit:
            next_attempt = check_attempt(contract, value, repo, slice_id, state_hash)
            if next_attempt > attempt:
                return {"status": "running", "phase_id": identifier, "reason": "Retrying failed slice check",
                        "technical_retries_used": next_attempt, "technical_retries_limit": limit}
        failures = []
        static_proven = not static_ids
        if static_ids:
            try:
                static_retry_proof(contract, value, repo, slice_id, previous, state_hash, static_ids,
                                   integration=integration)
                static_proven = True
            except (ValueError, OSError, KeyError):
                pass
        if (phase_status == "failed" and isinstance(summary, dict) and summary.get("command") == "checks"
                and static_proven
                and summary.get("exit_code") == 1 and (actual_exit == 1 or observation["status"] == "uncertain")
                and isinstance(repos, dict) and set(repos) == {repo} and isinstance(entry, dict)
                and entry.get("group") == "pre_review_checks" and isinstance(checks, dict)
                and set(checks) == declared and all(isinstance(item, dict) and item.get("selected") is True
                    and item.get("status") in ({"unsupported"} if check_id in static_ids else {"passed", "failed"})
                    for check_id, item in checks.items())):
            for check_id in sorted(declared):
                item = checks[check_id]
                if item.get("status") != "failed":
                    continue
                exit_code, path = item.get("exit_code"), evidence.get(check_id)
                if type(exit_code) is not int or exit_code == 0 or not path:
                    failures = []
                    break
                record = workflow.guarded_load(path, value)
                if not isinstance(record, dict) or record.get("exit_code") != exit_code:
                    raise ValueError("Slice check exit code differs from its evidence")
                dependencies, exclusions = workflow.capture_policy(str(contract), repo)
                checked_scope = sorted(set(previous["touched"]) | set(dependencies))
                capture_scope_path = out_dir / "capture-scope.json"
                runtime.guard(contract, [capture_scope_path])
                if workflow.scope_input(str(capture_scope_path), value) != checked_scope:
                    raise ValueError("Slice failure capture scope changed")
                after = workflow.fresh(value, repo, record["after_manifest"], checked_scope, exclusions)
                workflow.proof(value, repo, path, after, check_id, "orchestrator", expected_status="failed")
                failures.append({"id": check_id, "path": path, "sha256": workflow.guarded_sha(path, value),
                                 "source_path": record["after_manifest"],
                                 "source_sha256": workflow.guarded_sha(record["after_manifest"], value),
                                 "capture_scope_path": str(capture_scope_path),
                                 "capture_scope_sha256": workflow.guarded_sha(capture_scope_path, value)})
        return {"status": "blocked", "phase_id": identifier, "phase_status": phase_status,
                "reason": "Slice pre-review checks did not all produce passing evidence", "checks": checks,
                "evidence_paths": evidence, "observation": observation,
                "repairable_failures": failures,
                "technical_retries_used": attempt, "technical_retries_limit": limit}
    request_path = out_dir / "transition-request.json"
    repo_history = workflow.history(contract.parent / repo, value)
    if not repo_history or repo_history[0][2].get("status") != "initialized":
        raise ValueError("Slice check repository has no initialized scope")
    initial = repo_history[0][2]
    check_scope = sorted(set(previous["touched"]) | set(initial.get("source_scope", [])))
    check_source = workflow.state.capture(value["repo_paths"][repo], check_scope, initial.get("excludes", []),
                                          workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
    check_source_path = out_dir / "pre-review-source.json"
    runtime.guard(contract, [check_source_path])
    review.review.publish_once(check_source_path, check_source)
    request = {"status": "pre-review-passed", "source_manifest": integration["start_manifest"] if integration else previous["source_manifest"],
               "base_manifest": previous["base_manifest"], "touched": previous["touched"],
               "pre_review_source_manifest": str(check_source_path),
               "pre_review_evidence_paths": [evidence[item["id"]] for item in value["pre_review_checks"][repo]]}
    if attempt:
        base = "auto-slice-pre-review-" + state_hash
        retired = []
        for number in range(attempt):
            prior = base if number == 0 else base + "-retry-" + str(number)
            prior_marker, *_ = preintent_retry.paths(contract, prior)
            runtime.guard(contract, [prior_marker])
            if workflow.guarded_exists(prior_marker, value):
                retired.append(prior)
        if retired:
            request["slice_pre_review_retry"] = {"successful_phase": identifier, "retired_phases": retired}
    if integration is not None:
        request.update(action="dependency-recheck", integration_path=str(integration_path))
    if previous.get("deliverable_manifest_path"):
        request["deliverable_manifest_path"] = previous["deliverable_manifest_path"]
    runtime.guard(contract, [request_path])
    review.review.publish_once(request_path, request)
    out = contract.parent / repo / "slices" / slice_id / ("state-" + str(len(events) + 1) + ".json")
    review.helper(project, "slice-transition", "--contract", contract, "--repo", repo, "--slice", slice_id,
                  "--schedule", value["slice_schedules"][repo]["path"], "--file", request_path, "--out", out)
    return {"status": "pre-review-passed", "phase_id": identifier, "state_path": str(out),
            "evidence_paths": request["pre_review_evidence_paths"]}
