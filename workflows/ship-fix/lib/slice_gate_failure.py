"""Bind a slice check failure to the audited source and actual check operation."""

from pathlib import Path
import importlib.util
import re


def dependency_module():
    spec = importlib.util.spec_from_file_location("ship_slice_dependency_failure", Path(__file__).with_name("slice_dependency_failure.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verify_dependency_checkpoint(contract, repo, slice_id, previous_path, state_sha, dependency, seals, *, workflow, value):
    """Verify historical recheck authority independently of the current run state."""
    policies, _ = workflow.helper_contract_binding(str(contract), workflow.read_policy(value),
                                                    value.get("_expected_contract_sha256"))
    if policies:
        value = workflow.with_read_policy(value, policies)
    workflow.require(isinstance(dependency, dict) and set(dependency) == {"path", "sha256"}
                     and isinstance(dependency.get("path"), str) and dependency["path"]
                     and isinstance(dependency.get("sha256"), str) and dependency["sha256"]
                     and seals.get(dependency["path"]) == dependency["sha256"],
                     "Dependency failure checkpoint is not sealed")
    workflow.require(workflow.guarded_sha(dependency["path"], value) == dependency["sha256"],
                     "Dependency failure checkpoint changed")
    saved = workflow.guarded_load(dependency["path"], value)
    workflow.require(isinstance(saved, dict), "Invalid dependency failure checkpoint")
    if saved.get("kind") == "autonomous-slice-failed-check-checkpoint-v1":
        workflow.require(not policies, "Failed-check dependency observation requires unrestricted read policy")
        checkpoint = workflow.verify_failed_check_checkpoint(str(contract), repo, slice_id,
                                                              dependency["path"], dependency["sha256"])
    else:
        workflow.require("kind" not in saved, "Unknown dependency failure checkpoint")
        checkpoint = workflow.verify_slice_plan_gap_checkpoint(str(contract), repo, slice_id,
                                                                dependency["path"], dependency["sha256"])
    workflow.require(checkpoint.get("mode") == "dependency-recheck"
                     and checkpoint.get("previous_state_path") == str(previous_path)
                     and checkpoint.get("previous_state_sha256") == state_sha
                     and isinstance(checkpoint.get("start_manifest"), str)
                     and isinstance(checkpoint.get("start_manifest_sha256"), str)
                     and seals.get(checkpoint.get("start_manifest")) == checkpoint.get("start_manifest_sha256"),
                     "Dependency failure checkpoint differs from its predecessor")
    return checkpoint


def verify_prior_attempts(contract, value, repo, slice_id, previous_path, previous, count, seals, *, workflow, checks,
                          dependency=None):
    """Replay the sealed retry decisions without reading the current source."""
    operations, telemetry = contract.parent / "operations", contract.parent / "telemetry"
    state_sha = seals[str(previous_path)]
    expected_locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=checks.journal)
    last_end = workflow.timestamp(previous["at"])
    for index in range(count):
        identifier, _, scope, argv = checks.parameters(contract, value, repo, slice_id, previous, state_sha, index)
        task_path, intent_path = (operations / (identifier + suffix) for suffix in ("-gate-task.json", "-intent.json"))
        stdout, stderr = (operations / (identifier + suffix) for suffix in ("-stdout", "-stderr"))
        start_path, end_path = (telemetry / (identifier + suffix) for suffix in ("-start.json", "-end.json"))
        marker, *_ = checks.preintent_retry.paths(contract, identifier)
        if str(marker) in seals:
            paths = checks.preintent_retry.validate(contract, value, repo, identifier, state_sha,
                workflow=workflow, journal=checks.journal, live=False, slice_id=slice_id)
            workflow.require(all(path in seals and workflow.guarded_sha(path, value) == seals[path] for path in paths)
                             and str(scope) in seals, "Prior slice check retirement is not sealed")
            task, start = workflow.guarded_load(task_path, value), workflow.guarded_load(start_path, value)
            workflow.require(task.get("argv") == argv and task.get("locks") == expected_locks
                             and workflow.scope_input(str(scope), value) == previous["touched"]
                             and (task.get("integration_path"), task.get("integration_sha256")) ==
                             ((dependency["path"], dependency["sha256"]) if dependency else (None, None))
                             and last_end <= workflow.timestamp(start.get("at")),
                             "Prior retired slice check differs from its predecessor")
            last_end = workflow.timestamp(start["at"])
            continue
        task, intent, start, end = [workflow.guarded_load(path, value) for path in (task_path, intent_path, start_path, end_path)]
        handoff = checks.load("check_handoff_evidence").paths(contract, value, identifier, workflow=workflow)
        workflow.require(all(path in seals and workflow.guarded_sha(path, value) == seals[path] for path in handoff),
                         "Prior slice check handoff is not sealed")
        workflow.require(all(isinstance(item, dict) for item in (task, intent, start, end)),
                         "Invalid prior slice check operation")
        workflow.require(task.get("schema_version") == 1 and task.get("id") == identifier
                         and task.get("contract_path") == str(contract) and task.get("contract_sha256") == seals[str(contract)]
                         and task.get("repo") == repo and task.get("slice_id") == slice_id
                         and task.get("state_path") == str(previous_path) and task.get("state_sha256") == state_sha
                         and task.get("argv") == argv and intent.get("argv") == argv
                         and intent.get("cwd") == task.get("cwd") and intent.get("locks") == task.get("locks") == expected_locks
                         and intent.get("stdin_sha256") is None and intent.get("policy_contract") == str(contract)
                         and workflow.scope_input(str(scope), value) == previous["touched"],
                         "Prior slice check task differs from its predecessor")
        workflow.require((task.get("integration_path"), task.get("integration_sha256")) ==
                         ((dependency["path"], dependency["sha256"]) if dependency else (None, None)),
                         "Prior slice check integration binding differs")
        identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                    "phase_id": identifier, "phase": "pre-review", "slice_id": slice_id}
        workflow.require(all(start.get(key) == item and end.get(key) == item for key, item in identity.items())
                         and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                         and end.get("status") == "failed" and end.get("start_sha256") == seals[str(start_path)]
                         and last_end <= workflow.timestamp(start.get("at")) <= workflow.timestamp(end.get("at")),
                         "Prior slice check phase boundaries differ")
        last_end = workflow.timestamp(end["at"])
        result_path = operations / (identifier + "-result.json")
        if str(result_path) in seals:
            result = workflow.guarded_load(result_path, value)
            workflow.require(isinstance(result, dict) and result.get("schema_version") == 1
                             and result.get("id") == identifier and result.get("intent_sha256") == seals[str(intent_path)]
                             and result.get("exit_code") == 1 and result.get("stdout_sha256") == seals[str(stdout)]
                             and result.get("stderr_sha256") == seals[str(stderr)], "Prior slice check result differs")
        else:
            process_path, end_process_path = (operations / (identifier + suffix) for suffix in ("-process.json", "-process-end.json"))
            process, process_end = workflow.guarded_load(process_path, value), workflow.guarded_load(end_process_path, value)
            workflow.require(isinstance(process, dict) and isinstance(process_end, dict)
                             and process.get("schema_version") == process_end.get("schema_version") == 1
                             and process.get("id") == process_end.get("id") == identifier
                             and process.get("intent_sha256") == seals[str(intent_path)]
                             and type(process.get("group")) is int and process["group"] > 0
                             and process_end.get("group") == process["group"]
                             and process_end.get("start_sha256") == seals[str(process_path)]
                             and process_end.get("stdout_sha256") == seals[str(stdout)]
                             and process_end.get("stderr_sha256") == seals[str(stderr)], "Prior slice check process differs")
        summary = workflow.guarded_load(stdout, value)
        repos = summary.get("repos") if isinstance(summary, dict) else None
        entry = repos.get(repo) if isinstance(repos, dict) and set(repos) == {repo} else None
        results = entry.get("checks") if isinstance(entry, dict) else None
        declared = {item["id"] for item in value["pre_review_checks"][repo]}
        static_ids = {item["id"] for item in value["pre_review_checks"][repo]
                      if value.get("autonomy") is not None and item.get("kind") == "static"}
        workflow.require(isinstance(summary, dict) and summary.get("command") == "checks"
                         and summary.get("status") == "failed" and summary.get("exit_code") == 1
                         and isinstance(entry, dict) and entry.get("group") == "pre_review_checks"
                         and isinstance(results, dict) and set(results) == declared
                         and all(isinstance(item, dict) and item.get("selected") is True
                                 and item.get("status") in ({"unsupported"} if check_id in static_ids else {"passed", "failed"})
                                 for check_id, item in results.items())
                         and any(item["status"] == "failed" for item in results.values()),
                         "Prior slice check did not justify a retry")
    return last_end


def prepare(project, contract, value, repo, slice_id, *, workflow, checks):
    """Return a replayable candidate; callers must publish and seal it before dispatch."""
    contract = Path(contract)
    workflow.require(contract.is_absolute() and contract.name == "contract.json", "Invalid slice failure contract")
    events = workflow.history(contract.parent / repo / "slices" / slice_id, value)
    workflow.require(events and events[-1][2].get("status") in {"implemented", "edited-unverified", "accepted"},
                     "Slice failure requires the current implementation state")
    workflow.audit_slice_history(str(contract), repo, slice_id, strict=True)
    state_path, previous = events[-1][1:]
    state_sha = workflow.guarded_sha(state_path, value)
    schedule_path = value.get("slice_schedules", {}).get(repo, {}).get("path")
    _, plan = workflow.checked_slice_schedule(value, repo, schedule_path)
    dependency = (dependency_module().active_checkpoint(contract, value, repo, slice_id, state_path, workflow=workflow)
                  if previous.get("status") == "accepted" else None)
    integration_path = dependency["path"] if dependency else None
    result = checks.advance(project, contract, repo, slice_id, integration_path=integration_path)
    failures = result.get("repairable_failures") if isinstance(result, dict) else None
    workflow.require(result.get("status") == "blocked" and result.get("phase_status") == "failed"
                     and isinstance(failures, list) and failures, "Slice check has no repairable failure")
    phase_id = result.get("phase_id")
    workflow.require(isinstance(phase_id, str), "Slice failure phase is missing")
    operations = contract.parent / "operations"
    telemetry = contract.parent / "telemetry"
    scope = contract.parent / "tasks" / (phase_id + "-scope.json")
    paths = [contract, state_path, Path(previous["source_manifest"]), Path(schedule_path), scope, operations / (phase_id + "-gate-task.json"),
             operations / (phase_id + "-intent.json"),
             operations / (phase_id + "-stdout"), operations / (phase_id + "-stderr"),
             telemetry / (phase_id + "-start.json"), telemetry / (phase_id + "-end.json")]
    paths.extend(map(Path, checks.load("check_handoff_evidence").paths(contract, value, phase_id, workflow=workflow)))
    if dependency:
        paths.append(Path(integration_path))
        paths.append(Path(dependency["record"]["start_manifest"]))
    observation = result.get("observation", {})
    if observation.get("status") == "finished":
        paths.append(operations / (phase_id + "-result.json"))
    else:
        workflow.require(observation.get("status") == "uncertain"
                         and observation.get("process", {}).get("status") == "exited",
                         "Slice failure operation has not completed")
        paths.extend(operations / (phase_id + suffix) for suffix in ("-process.json", "-process-end.json"))
    match = re.fullmatch(r"(auto-slice-pre-review-[0-9a-f]{64})(?:-retry-([1-9][0-9]*))?", phase_id)
    workflow.require(match is not None, "Invalid slice failure phase")
    attempt = int(match.group(2) or 0)
    workflow.require(attempt == value.get("autonomy", {}).get("technical_retries", 0),
                     "Slice failure retries have not been exhausted")
    for index in range(attempt):
        prior = match.group(1) if index == 0 else match.group(1) + "-retry-" + str(index)
        marker, *_ = checks.preintent_retry.paths(contract, prior)
        workflow.guard_path(marker, value)
        if workflow.guarded_exists(marker, value):
            retired = checks.preintent_retry.validate(contract, value, repo, prior, state_sha,
                workflow=workflow, journal=checks.journal, slice_id=slice_id)
            paths.extend(map(Path, retired))
            paths.append(contract.parent / "tasks" / (prior + "-scope.json"))
            continue
        paths.extend([contract.parent / "tasks" / (prior + "-scope.json"),
                      *(operations / (prior + suffix) for suffix in ("-gate-task.json", "-intent.json", "-stdout", "-stderr")),
                      *(telemetry / (prior + suffix) for suffix in ("-start.json", "-end.json"))])
        paths.extend(map(Path, checks.load("check_handoff_evidence").paths(contract, value, prior, workflow=workflow)))
        observed = checks.journal.inspect(operations, prior)
        if observed.get("status") == "finished":
            paths.append(operations / (prior + "-result.json"))
        else:
            workflow.require(observed.get("status") == "uncertain"
                             and observed.get("process", {}).get("status") == "exited",
                             "Prior slice check attempt has not completed")
            paths.extend(operations / (prior + suffix) for suffix in ("-process.json", "-process-end.json"))
    identifiers = []
    for failure in failures:
        workflow.require(isinstance(failure, dict) and set(failure) == {
            "id", "path", "sha256", "source_path", "source_sha256", "capture_scope_path", "capture_scope_sha256"},
            "Invalid slice failure reference")
        identifiers.append(failure["id"])
        for key in ("path", "source_path", "capture_scope_path"):
            path = Path(failure[key])
            workflow.require(path.is_absolute() and workflow.guarded_sha(path, value) == failure[key.replace("path", "sha256")],
                             "Slice failure reference changed")
            paths.append(path)
        evidence = workflow.guarded_load(failure["path"], value)
        paths.extend(Path(item) for item in evidence.get("artifact_hashes", {}))
    static_ids = {item["id"] for item in value["pre_review_checks"][repo]
                  if value.get("autonomy") is not None and item.get("kind") == "static"}
    if static_ids:
        paths.extend(map(Path, checks.static_retry_proof(contract, value, repo, slice_id, previous, state_sha,
            static_ids, integration=dependency["record"] if dependency else None)))
    workflow.require(identifiers == sorted(set(identifiers)), "Slice failures must be uniquely ordered")
    hashes = {str(path): workflow.guarded_sha(path, value) for path in paths}
    after = workflow.history(contract.parent / repo / "slices" / slice_id, value)
    workflow.require(after and after[-1][1] == state_path and workflow.guarded_sha(state_path, value) == state_sha,
                     "Slice state changed while binding the failure")
    rechecked = checks.advance(project, contract, repo, slice_id, integration_path=integration_path)
    workflow.require(rechecked.get("status") == "blocked" and rechecked.get("phase_id") == phase_id
                     and rechecked.get("repairable_failures") == failures
                     and all(workflow.guarded_sha(path, value) == digest for path, digest in hashes.items()),
                     "Slice failure changed while binding its operation")
    record = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
            "contract_path": str(contract), "contract_sha256": hashes[str(contract)],
            "state_path": str(state_path), "state_sha256": state_sha,
            "schedule_path": schedule_path, "schedule_sha256": plan["schedule_sha256"],
            "phase_id": phase_id, "failures": failures, "artifact_hashes": hashes}
    if dependency:
        record["dependency_checkpoint"] = {"path": dependency["path"], "sha256": dependency["sha256"]}
    return record


def publish(project, contract, value, repo, slice_id, *, workflow, checks):
    """Publish the exact failure once, refusing to replace an earlier observation."""
    contract = Path(contract)
    record = prepare(project, contract, value, repo, slice_id, workflow=workflow, checks=checks)
    directory = contract.parent / repo / "slices" / slice_id / "gate-failures"
    path = directory / (record["phase_id"] + ".json")
    workflow.guard_path(path, value)
    with workflow.state.open_directory(directory, create=True):
        pass
    checks.review.review.publish_once(path, record)
    workflow.require(prepare(project, contract, value, repo, slice_id, workflow=workflow, checks=checks) == record,
                     "Slice failure changed during publication")
    return {"path": str(path), "sha256": workflow.guarded_sha(path, value), "record": record}


def verify_historical(contract, value, repo, slice_id, path, expected_sha, previous_path, *, workflow, checks):
    """Verify a failure against an independently sealed reference after source edits.

    This verifies the check evidence, but is not by itself authorization to edit:
    the caller must also audit the author operation and the repair budget.
    """
    contract, path, previous_path = map(Path, (contract, path, previous_path))
    workflow.require(workflow.guarded_sha(path, value) == expected_sha, "Slice failure record changed")
    record = workflow.guarded_load(path, value)
    workflow.require(isinstance(record, dict) and record.get("schema_version") == 1
                     and record.get("run_id") == value["run_id"] and record.get("repo") == repo
                     and record.get("slice_id") == slice_id and record.get("contract_path") == str(contract)
                     and record.get("state_path") == str(previous_path), "Slice failure binding differs")
    phase_id = record.get("phase_id")
    workflow.require(isinstance(phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id)
                     and phase_id not in {".", ".."} and path == contract.parent / repo / "slices" / slice_id
                     / "gate-failures" / (phase_id + ".json"), "Invalid slice failure record location")
    seals = record.get("artifact_hashes")
    workflow.require(isinstance(seals, dict) and seals.get(str(contract)) == record.get("contract_sha256")
                     and seals.get(str(previous_path)) == record.get("state_sha256")
                     and seals.get(record.get("schedule_path")) == record.get("schedule_sha256"),
                     "Slice failure binding is not sealed")
    workflow.check_seals(seals, value)
    previous = workflow.guarded_load(previous_path, value)
    workflow.require(previous.get("status") in {"implemented", "edited-unverified", "accepted"}
                     and previous.get("repo") == repo and previous.get("slice_id") == slice_id,
                     "Invalid slice failure predecessor")
    dependency = record.get("dependency_checkpoint")
    if previous.get("status") == "accepted":
        integration = verify_dependency_checkpoint(contract, repo, slice_id, previous_path, record["state_sha256"], dependency,
                                                    seals, workflow=workflow, value=value)
    else:
        integration = None
        workflow.require(dependency is None, "Unexpected dependency failure checkpoint")
    static_ids = {item["id"] for item in value["pre_review_checks"][repo]
                  if value.get("autonomy") is not None and item.get("kind") == "static"}
    if static_ids:
        paths = checks.static_retry_proof(contract, value, repo, slice_id, previous, record["state_sha256"],
                                          static_ids, integration=integration, historical_seals=seals)
        workflow.require(all(str(item) in seals and workflow.guarded_sha(item, value) == seals[str(item)]
                             for item in paths), "Static retry evidence is not fully sealed")
    workflow.require(record.get("schedule_path") == value.get("slice_schedules", {}).get(repo, {}).get("path"),
                     "Slice failure schedule differs")
    match = re.fullmatch(r"auto-slice-pre-review-([0-9a-f]{64})(?:-retry-([1-9][0-9]*))?", phase_id)
    workflow.require(match and match.group(1) == record["state_sha256"], "Slice failure phase differs from its state")
    attempt = int(match.group(2) or 0)
    workflow.require(attempt == value.get("autonomy", {}).get("technical_retries", 0),
                     "Slice check retries have not been exhausted")
    for index in range(attempt):
        prior = "auto-slice-pre-review-" + match.group(1)
        if index:
            prior += "-retry-" + str(index)
        marker, *_ = checks.preintent_retry.paths(contract, prior)
        if str(marker) in seals:
            required = [*checks.preintent_retry.paths(contract, prior),
                        contract.parent / "tasks" / (prior + "-scope.json")]
            workflow.require(all(str(item) in seals for item in required),
                             "Prior retired slice check is not fully sealed")
            continue
        required = [contract.parent / "tasks" / (prior + "-scope.json"),
                    *(contract.parent / "operations" / (prior + suffix) for suffix in
                      ("-gate-task.json", "-intent.json", "-stdout", "-stderr")),
                    *(contract.parent / "telemetry" / (prior + suffix) for suffix in ("-start.json", "-end.json"))]
        operation = contract.parent / "operations"
        completed = (str(operation / (prior + "-result.json")) in seals or
                     all(str(operation / (prior + suffix)) in seals for suffix in ("-process.json", "-process-end.json")))
        workflow.require(completed and all(str(item) in seals for item in required),
                         "Prior slice check attempt is not fully sealed")
    last_end = verify_prior_attempts(contract, value, repo, slice_id, previous_path, previous, attempt, seals,
                                     workflow=workflow, checks=checks, dependency=dependency)
    expected_id, out_dir, scope, argv = checks.parameters(contract, value, repo, slice_id, previous,
                                                            record["state_sha256"], attempt)
    workflow.require(expected_id == phase_id and str(scope) in seals
                     and workflow.scope_input(str(scope), value) == previous.get("touched"),
                     "Slice failure scope differs from its predecessor")
    operations, telemetry = contract.parent / "operations", contract.parent / "telemetry"
    task_path = operations / (phase_id + "-gate-task.json")
    intent_path = operations / (phase_id + "-intent.json")
    start_path, end_path = telemetry / (phase_id + "-start.json"), telemetry / (phase_id + "-end.json")
    stdout_path, stderr_path = operations / (phase_id + "-stdout"), operations / (phase_id + "-stderr")
    workflow.require(all(str(item) in seals for item in (task_path, intent_path, start_path, end_path, stdout_path, stderr_path)),
                     "Slice failure operation is not sealed")
    task, intent = workflow.guarded_load(task_path, value), workflow.guarded_load(intent_path, value)
    handoff = checks.load("check_handoff_evidence").paths(contract, value, phase_id, workflow=workflow)
    workflow.require(all(item in seals and workflow.guarded_sha(item, value) == seals[item] for item in handoff),
                     "Slice failure handoff is not sealed")
    start, end = workflow.guarded_load(start_path, value), workflow.guarded_load(end_path, value)
    workflow.require(all(isinstance(item, dict) for item in (task, intent, start, end)),
                     "Invalid slice failure operation records")
    expected_locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=checks.journal)
    workflow.require(task.get("schema_version") == 1 and task.get("id") == phase_id
                     and task.get("contract_path") == str(contract) and task.get("contract_sha256") == record["contract_sha256"]
                     and task.get("repo") == repo and task.get("slice_id") == slice_id
                     and task.get("state_path") == str(previous_path) and task.get("state_sha256") == record["state_sha256"]
                     and task.get("argv") == argv and intent.get("argv") == argv
                     and intent.get("cwd") == task.get("cwd") and intent.get("locks") == task.get("locks") == expected_locks
                     and intent.get("stdin_sha256") is None and intent.get("policy_contract") == str(contract),
                     "Slice failure operation differs from its task")
    workflow.require((task.get("integration_path"), task.get("integration_sha256")) ==
                     ((dependency["path"], dependency["sha256"]) if dependency else (None, None)),
                     "Slice failure operation integration binding differs")
    identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                "phase_id": phase_id, "phase": "pre-review", "slice_id": slice_id}
    workflow.require(all(start.get(key) == item and end.get(key) == item for key, item in identity.items())
                     and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                     and end.get("status") == "failed" and end.get("start_sha256") == seals[str(start_path)],
                     "Slice failure phase boundaries differ")
    workflow.require(last_end <= workflow.timestamp(start.get("at"))
                     <= workflow.timestamp(end.get("at")), "Slice failure phase predates its predecessor")
    result_path = operations / (phase_id + "-result.json")
    if str(result_path) in seals:
        result = workflow.guarded_load(result_path, value)
        workflow.require(isinstance(result, dict) and result.get("schema_version") == 1
                         and result.get("id") == phase_id and result.get("intent_sha256") == seals[str(intent_path)]
                         and result.get("exit_code") == 1 and result.get("stdout_sha256") == seals[str(stdout_path)]
                         and result.get("stderr_sha256") == seals[str(stderr_path)],
                         "Slice failure operation result differs")
    else:
        process_path, process_end_path = (operations / (phase_id + suffix) for suffix in ("-process.json", "-process-end.json"))
        workflow.require(str(process_path) in seals and str(process_end_path) in seals, "Slice failure process is not sealed")
        process, process_end = workflow.guarded_load(process_path, value), workflow.guarded_load(process_end_path, value)
        workflow.require(isinstance(process, dict) and isinstance(process_end, dict)
                         and process.get("schema_version") == 1 and process_end.get("schema_version") == 1
                         and process.get("id") == phase_id and process.get("intent_sha256") == seals[str(intent_path)]
                         and type(process.get("group")) is int and process["group"] > 0
                         and process_end.get("id") == phase_id and process_end.get("group") == process["group"]
                         and process_end.get("start_sha256") == seals[str(process_path)]
                         and process_end.get("stdout_sha256") == seals[str(stdout_path)]
                         and process_end.get("stderr_sha256") == seals[str(stderr_path)],
                         "Slice failure process boundaries differ")
    prior_source_path = previous.get("source_manifest")
    workflow.require(isinstance(prior_source_path, str) and prior_source_path in seals,
                     "Slice failure predecessor source is not sealed")
    workflow.require(previous.get("artifact_hashes", {}).get(prior_source_path) == seals[prior_source_path],
                     "Slice failure predecessor source differs from its state seal")
    prior_source = workflow.manifest(value, repo, prior_source_path)
    names = workflow.source_names(value, repo)
    prior_files = names.files(prior_source["files"])
    failures = record.get("failures")
    workflow.require(isinstance(failures, list) and failures, "Slice failure has no checks")
    ids = []
    allowed = {item["id"] for item in value["pre_review_checks"][repo]}
    static_ids = {item["id"] for item in value["pre_review_checks"][repo]
                  if value.get("autonomy") is not None and item.get("kind") == "static"}
    summary = workflow.guarded_load(stdout_path, value)
    repos = summary.get("repos") if isinstance(summary, dict) else None
    entry = repos.get(repo) if isinstance(repos, dict) and set(repos) == {repo} else None
    results = entry.get("checks") if isinstance(entry, dict) else None
    workflow.require(isinstance(summary, dict) and summary.get("command") == "checks" and summary.get("status") == "failed"
                     and summary.get("exit_code") == 1 and isinstance(entry, dict)
                     and entry.get("group") == "pre_review_checks" and isinstance(results, dict)
                     and set(results) == allowed and all(isinstance(item, dict) and item.get("selected") is True
                         and item.get("status") in ({"unsupported"} if check_id in static_ids else {"passed", "failed"})
                         for check_id, item in results.items()),
                     "Slice failure output does not contain complete check results")
    for failure in failures:
        workflow.require(isinstance(failure, dict) and set(failure) == {
            "id", "path", "sha256", "source_path", "source_sha256", "capture_scope_path", "capture_scope_sha256"},
            "Invalid historical slice failure reference")
        identifier = failure["id"]
        workflow.require(identifier in allowed, "Slice failure is not a declared pre-review check")
        ids.append(identifier)
        for key in ("path", "source_path", "capture_scope_path"):
            workflow.require(seals.get(failure[key]) == failure[key.replace("path", "sha256")],
                             "Slice failure reference is not sealed")
        result = results[identifier]
        expected_path = str(workflow.check_paths.artifact(out_dir, identifier, "-record.json"))
        workflow.require(result.get("status") == "failed" and type(result.get("exit_code")) is int
                         and result["exit_code"] != 0 and result.get("evidence") == {
                             "path": expected_path, "sha256": failure["sha256"]}
                         and failure["path"] == expected_path,
                         "Slice failure evidence differs from operation output")
        evidence = workflow.guarded_load(expected_path, value)
        workflow.require(evidence.get("exit_code") == result["exit_code"]
                         and evidence.get("after_manifest") == failure["source_path"],
                         "Slice failure evidence differs from its check")
        dependencies, _ = workflow.capture_policy(str(contract), repo)
        workflow.require(failure["capture_scope_path"] == str(out_dir / "capture-scope.json")
                         and workflow.scope_input(failure["capture_scope_path"], value)
                         == sorted(set(previous["touched"]) | set(dependencies)), "Slice failure capture scope differs")
        source = workflow.manifest(value, repo, failure["source_path"])
        source_files = names.files(source["files"])
        workflow.require(source.get("head") == prior_source.get("head")
                         and all(source_files.get(key, workflow.state.MISSING) == content
                                 for key, content in prior_files.items()),
                         "Slice failure source differs from its predecessor")
        proof_paths = workflow.proof(value, repo, failure["path"], source, identifier, "orchestrator",
                                     expected_status="failed", historical_seals=seals)
        workflow.require(all(str(Path(item)) in seals for item in proof_paths),
                         "Slice failure proof is not fully sealed")
    workflow.require(ids == sorted(key for key, item in results.items() if item["status"] == "failed"),
                     "Slice failures differ from operation output")
    return record
