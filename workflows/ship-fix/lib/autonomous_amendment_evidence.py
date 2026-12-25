"""Publish source-bound amendment evidence for the independent checker."""

import hashlib
import importlib.util
import json
from pathlib import Path
import re


def capture_artifact(path, value, *, workflow, parse=True):
    """Hash the same guarded bytes that are parsed for an evidence decision."""
    path = Path(path)
    workflow.guard_path(path, value)
    policies = workflow.read_policy(value)
    guarded = workflow.state.guard_excluded_paths(path, policies, pinned=bool(policies))
    if not policies:
        guarded = guarded.resolve()
    with workflow.state.capture_open(guarded) as handle:
        content = handle.read()
    return (json.loads(content) if parse else None), hashlib.sha256(content).hexdigest()


def protection_seals(contract, value, repo, identifier, task, *, workflow, capture, seals):
    """Validate and seal the protected source baseline referenced by a check task."""
    protection = task.get("protection")
    reference = protection.get("baselines") if isinstance(protection, dict) else None
    workflow.require(isinstance(reference, dict) and isinstance(reference.get("path"), str)
                     and isinstance(reference.get("sha256"), str), "Prior amendment check lacks protected baselines")
    baseline_path = Path(reference["path"])
    protected = workflow.guarded_resolve(Path(contract), value).parent / repo / "author" / identifier / "protected-baselines"
    workflow.require(baseline_path.is_absolute() and baseline_path.name == "baselines.json"
                     and baseline_path.parent.parent == protected
                     and re.fullmatch(r"candidate-[0-9a-f]{32}", baseline_path.parent.name),
                     "Prior amendment baseline record is outside its operation")
    captured_baseline = capture(baseline_path)
    workflow.require(seals[str(baseline_path)] == reference["sha256"], "Prior amendment baseline record changed")
    protection_spec = importlib.util.spec_from_file_location("ship_amendment_prior_protection",
                                                              Path(__file__).with_name("git_protected_baselines.py"))
    protection_module = importlib.util.module_from_spec(protection_spec)
    protection_spec.loader.exec_module(protection_module)
    source = protection.get("source")
    workflow.require(isinstance(source, dict) and isinstance(source.get("files"), dict),
                     "Invalid prior amendment source protection")
    baseline = protection_module.verify(reference, contract, value, repo, identifier, source,
                                         sorted(source["files"]), workflow=workflow)
    workflow.require(baseline == captured_baseline, "Amendment baseline changed during verification")
    baseline_dir = Path(baseline["baseline_dir"])
    for relative, expected_state in baseline["states"].items():
        marker = workflow.state.baseline_marker_directory(baseline_dir) / (workflow.state.digest(relative) + ".json")
        marker_data = capture(marker)
        workflow.require(marker_data == {"path": relative, "state": expected_state},
                         "Prior amendment baseline marker changed")
        if isinstance(expected_state, dict) and expected_state.get("kind") == "file":
            target = baseline_dir / relative
            capture(target, parse=False)
            workflow.require(seals[str(target)] == expected_state.get("sha256"),
                             "Prior amendment baseline content changed")


def process_seals(operations, value, identifier, intent_path, stdout, stderr, *, workflow, capture, seals, required=False):
    """Verify any process-group records against the captured journal output."""
    process_path, end_path = [operations / (identifier + suffix) for suffix in ("-process.json", "-process-end.json")]
    workflow.guard_path(process_path, value)
    workflow.guard_path(end_path, value)
    present = (workflow.guarded_exists(process_path, value), workflow.guarded_exists(end_path, value))
    if present == (False, False) and not required:
        return
    workflow.require(present == (True, True), "Amendment process exit is not confirmed")
    process, end = capture(process_path), capture(end_path)
    workflow.require(isinstance(process, dict) and isinstance(end, dict)
                     and process.get("schema_version") == end.get("schema_version") == 1
                     and process.get("id") == end.get("id") == identifier
                     and process.get("intent_sha256") == seals[str(intent_path)]
                     and type(process.get("group")) is int and process["group"] > 0
                     and end.get("group") == process["group"]
                     and end.get("start_sha256") == seals[str(process_path)]
                     and end.get("stdout_sha256") == seals[str(stdout)]
                     and end.get("stderr_sha256") == seals[str(stderr)] and not end.get("deadline_expired"),
                     "Amendment process evidence differs")


def require_task(task, contract, value, repo, state_sha, criterion, identifier, attempt, *, workflow):
    keys = {"schema_version", "id", "contract_path", "contract_sha256", "state_path", "state_sha256",
            "repo", "host", "executable", "criterion_id", "attempt", "protection", "cwd", "argv", "locks"}
    workflow.require(isinstance(task, dict) and set(task) == keys and task.get("schema_version") == 1
                     and task.get("id") == identifier and task.get("contract_path") == str(contract)
                     and task.get("contract_sha256") == workflow.guarded_sha(contract, value)
                     and task.get("state_sha256") == state_sha and task.get("repo") == repo
                     and task.get("criterion_id") == criterion and type(task.get("attempt")) is int
                     and task["attempt"] == attempt and task.get("host") in {"codex", "claude"}
                     and isinstance(task.get("executable"), str) and Path(task["executable"]).is_absolute()
                     and isinstance(task.get("cwd"), str) and Path(task["cwd"]).is_absolute()
                     and isinstance(task.get("argv"), list) and task["argv"]
                     and all(isinstance(item, str) and item for item in task["argv"])
                     and isinstance(task.get("locks"), list) and isinstance(task.get("protection"), dict)
                     and isinstance(task.get("state_path"), str), "Invalid amendment check task")
    state_path = Path(task["state_path"])
    workflow.require(state_path.is_absolute() and state_path.parent == Path(contract).parent / repo
                     and workflow.guarded_sha(state_path, value) == state_sha, "Amendment check state differs")


def prior_attempt_seals(contract, value, repo, state_sha, criterion, prefix, count, *, workflow):
    """Retain the observed reason each earlier amendment check was retired or retried."""
    workflow.require(count <= value.get("autonomy", {}).get("technical_retries", 0),
                     "Amendment check retry budget exceeded")
    operations = Path(contract).parent / "operations"
    seals = {}
    def capture(path, *, parse=True):
        data, digest = capture_artifact(path, value, workflow=workflow, parse=parse)
        seals[str(path)] = digest
        return data
    spec = importlib.util.spec_from_file_location("ship_amendment_prior_handoff", Path(__file__).with_name("check_handoff_evidence.py"))
    handoff = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(handoff)
    for number in range(count):
        identifier = prefix if number == 0 else prefix + "-retry-" + str(number)
        task_path = operations / (identifier + "-amendment-task.json")
        intent_path = operations / (identifier + "-intent.json")
        marker_path = operations / (identifier + "-amendment-retry.json")
        workflow.guard_path(marker_path, value)
        task = capture(task_path)
        require_task(task, contract, value, repo, state_sha, criterion, identifier, number, workflow=workflow)
        protection_seals(contract, value, repo, identifier, task, workflow=workflow, capture=capture, seals=seals)
        if workflow.guarded_exists(marker_path, value):
            marker = capture(marker_path)
            for suffix in ("-intent.json", "-process.json", "-process-end.json", "-result.json",
                           "-handoff-complete.json", "-handoff-failure.json"):
                conflicting = operations / (identifier + suffix)
                workflow.guard_path(conflicting, value)
                workflow.require(not workflow.guarded_exists(conflicting, value),
                                 "Retired amendment worker has conflicting operation evidence")
            diagnostic = operations / (identifier + "-worker-stderr")
            request_path = operations / (identifier + "-worker-request.json")
            capture(diagnostic, parse=False)
            request = capture(request_path)
            expected = {"schema_version": 1, "id": identifier, "argv": task.get("argv"), "cwd": task.get("cwd"),
                        "stdin_sha256": None, "locks": task.get("locks"), "policy_contract": str(contract)}
            digest = request.get("worker_binding_sha256") if isinstance(request, dict) else None
            if digest is not None:
                binding_path = operations / (identifier + "-worker-binding.json")
                binding = capture(binding_path)
                workflow.require(isinstance(binding, dict)
                                 and set(binding) == {"schema_version", "id", "contract_path", "contract_sha256", "binding_sha256"}
                                 and binding.get("schema_version") == 1 and binding.get("id") == identifier
                                 and binding.get("contract_path") == str(contract)
                                 and binding.get("contract_sha256") == task["contract_sha256"]
                                 and isinstance(binding.get("binding_sha256"), str)
                                 and re.fullmatch(r"[0-9a-f]{64}", binding["binding_sha256"])
                                 and seals[str(binding_path)] == digest, "Prior amendment worker binding differs")
                expected["worker_binding_sha256"] = digest
            workflow.require(seals[str(diagnostic)] != hashlib.sha256(b"").hexdigest()
                             and request == expected and isinstance(marker, dict)
                             and marker == {"schema_version": 1, "phase_id": identifier, "state_sha256": state_sha,
                                 "task_sha256": seals[str(task_path)], "launch_sha256": seals[str(request_path)],
                                 "diagnostic_sha256": seals[str(diagnostic)]},
                             "Prior amendment retirement evidence differs")
            continue
        intent = capture(intent_path)
        stdout, stderr = operations / (identifier + "-stdout"), operations / (identifier + "-stderr")
        capture(stdout, parse=False)
        capture(stderr, parse=False)
        workflow.require(isinstance(intent, dict) and intent.get("schema_version") == 1 and intent.get("id") == identifier
                         and intent.get("argv") == task.get("argv") and intent.get("cwd") == task.get("cwd")
                         and intent.get("locks") == task.get("locks") and intent.get("stdin_sha256") is None
                         and intent.get("policy_contract") == str(contract), "Prior amendment intent differs")
        result_path = operations / (identifier + "-result.json")
        workflow.guard_path(result_path, value)
        predispatch = False
        if workflow.guarded_exists(result_path, value):
            result = capture(result_path)
            workflow.require(isinstance(result, dict) and result.get("schema_version") == 1 and result.get("id") == identifier
                             and result.get("intent_sha256") == seals[str(intent_path)]
                             and (result.get("exit_code") is None or type(result.get("exit_code")) is int)
                             and (result.get("error") is None or isinstance(result.get("error"), str))
                             and (type(result.get("exit_code")) is int or bool(result.get("error")))
                             and result.get("stdout_sha256") == seals[str(stdout)]
                             and result.get("stderr_sha256") == seals[str(stderr)], "Prior amendment result differs")
            process_seals(operations, value, identifier, intent_path, stdout, stderr,
                          workflow=workflow, capture=capture, seals=seals)
            empty_hash = hashlib.sha256(b"").hexdigest()
            predispatch = (result.get("exit_code") is None and isinstance(result.get("error"), str)
                           and result["error"].startswith("Agent preflight failed: ")
                           and seals[str(stdout)] == seals[str(stderr)] == empty_hash
                           and str(operations / (identifier + "-process.json")) not in seals)
            evidence_input = Path(contract).parent / "amendment-checks" / repo / identifier / "evidence-input.json"
            workflow.guard_path(evidence_input, value)
            workflow.require(result.get("exit_code") not in {0, 1} or not workflow.guarded_exists(evidence_input, value),
                             "Completed amendment check cannot be skipped")
        else:
            process_seals(operations, value, identifier, intent_path, stdout, stderr,
                          workflow=workflow, capture=capture, seals=seals, required=True)
        seals.update(handoff.seals(contract, value, identifier, workflow=workflow, intent_sha256=seals[str(intent_path)],
                                   contract_sha256=task["contract_sha256"], predispatch=predispatch))
    return seals


def operation_seals(contract, value, repo, state_sha, criterion, identifier, *, workflow):
    """Validate and seal a bound amendment-check worker and its policy handoff."""
    prefix = "auto-amendment-check-" + state_sha + "-" + hashlib.sha256(criterion.encode()).hexdigest()
    match = re.fullmatch(re.escape(prefix) + r"(?:-retry-([1-9][0-9]*))?", identifier) if isinstance(identifier, str) else None
    workflow.require(match is not None,
                     "Invalid amendment check operation identity")
    operations = Path(contract).parent / "operations"
    retired = operations / (identifier + "-amendment-retry.json")
    workflow.guard_path(retired, value)
    workflow.require(not workflow.guarded_exists(retired, value), "Selected amendment worker was retired before intent")
    task_path, intent_path, result_path, stdout, stderr = [operations / (identifier + suffix) for suffix in
        ("-amendment-task.json", "-intent.json", "-result.json", "-stdout", "-stderr")]
    hashes = {}
    def capture(path, *, parse=True):
        data, hashes[str(path)] = capture_artifact(path, value, workflow=workflow, parse=parse)
        return data
    task, intent, result, summary = [capture(path) for path in (task_path, intent_path, result_path, stdout)]
    capture(stderr, parse=False)
    contract_sha = workflow.guarded_sha(contract, value)
    require_task(task, contract, value, repo, state_sha, criterion, identifier, int(match.group(1) or 0), workflow=workflow)
    workflow.require(all(isinstance(row, dict) and row.get("schema_version") == 1 for row in (task, intent, result))
                     and task.get("id") == identifier and task.get("contract_path") == str(contract)
                     and type(task.get("attempt")) is int and task["attempt"] == int(match.group(1) or 0)
                     and task.get("contract_sha256") == contract_sha
                     and task.get("state_sha256") == state_sha and task.get("repo") == repo
                     and task.get("criterion_id") == criterion and intent.get("id") == identifier
                     and intent.get("argv") == task.get("argv") and intent.get("cwd") == task.get("cwd")
                     and intent.get("locks") == task.get("locks") and intent.get("policy_contract") == str(contract)
                     and intent.get("stdin_sha256") is None and result.get("id") == identifier
                     and result.get("intent_sha256") == hashes[str(intent_path)]
                     and type(result.get("exit_code")) is int and result.get("exit_code") in {0, 1}
                     and result.get("error") is None
                     and result.get("stdout_sha256") == hashes[str(stdout)]
                     and result.get("stderr_sha256") == hashes[str(stderr)],
                     "Amendment check operation differs from its evidence")
    protection_seals(contract, value, repo, identifier, task, workflow=workflow, capture=capture, seals=hashes)
    process_seals(operations, value, identifier, intent_path, stdout, stderr,
                  workflow=workflow, capture=capture, seals=hashes)
    directory = Path(contract).parent / "amendment-checks" / repo / identifier
    execution_path = directory / "execution-result.json"
    start_path = Path(contract).parent / "telemetry" / (identifier + "-start.json")
    end_path = Path(contract).parent / "telemetry" / (identifier + "-end.json")
    execution, start, end = [capture(path) for path in (execution_path, start_path, end_path)]
    workflow.require(all(isinstance(row, dict) for row in (execution, start, end, summary))
                     and execution.get("criterion_id") == criterion and execution.get("phase_start_path") == str(start_path)
                     and start.get("phase_id") == end.get("phase_id") == identifier
                     and start.get("phase") == end.get("phase") == "requirement-check"
                     and end.get("checkpoint_path") == str(execution_path)
                     and end.get("checkpoint_sha256") == hashes[str(execution_path)]
                     and summary.get("execution_path") == str(execution_path)
                     and summary.get("evidence_input_path") == str(directory / "evidence-input.json")
                     and result["exit_code"] == (0 if execution.get("exit_code") == 0 else 1)
                     and end.get("status") == ("passed" if execution.get("exit_code") == 0 else "failed")
                     and summary.get("status") == ("passed" if execution.get("exit_code") == 0 else "failed"),
                     "Amendment check worker did not produce the selected execution")
    spec = importlib.util.spec_from_file_location("ship_amendment_handoff_evidence",
                                                  Path(__file__).with_name("check_handoff_evidence.py"))
    handoff = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(handoff)
    extra = handoff.seals(contract, value, identifier, workflow=workflow, intent_sha256=hashes[str(intent_path)],
                          contract_sha256=contract_sha)
    workflow.require(extra, "Amendment check has no bound handoff")
    prior = prior_attempt_seals(contract, value, repo, state_sha, criterion, prefix, int(match.group(1) or 0),
                                workflow=workflow)
    return {**prior, **hashes, **extra}


def location(contract, repo, state_sha):
    if not isinstance(state_sha, str) or len(state_sha) != 64 or any(c not in "0123456789abcdef" for c in state_sha):
        raise ValueError("Invalid amendment evidence state digest")
    return Path(contract).parent / "assessments" / repo / ("amendment-evidence-" + state_sha + ".json")


def validate(contract, value, repo, state_path, record, *, workflow):
    """Revalidate the selected evidence against the exact repository state."""
    state_path = workflow.absolute_file(state_path, value)
    state_sha = workflow.guarded_sha(state_path, value)
    workflow.require(isinstance(record, dict) and set(record) == {
        "schema_version", "run_id", "repo", "state_path", "state_sha256", "evidence"}
        and record.get("schema_version") == 1 and record.get("run_id") == value["run_id"]
        and record.get("repo") == repo and record.get("state_path") == str(state_path)
        and record.get("state_sha256") == state_sha and isinstance(record.get("evidence"), list),
        "Invalid amendment evidence selection")
    history = workflow.history(Path(contract).parent / repo, value)
    workflow.require(history and history[-1][1] == state_path and history[-1][2].get("status") == "gates-passed",
                     "Amendment evidence state changed")
    previous = history[-1][2]
    scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
    final = workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
    available = {criterion["id"] for registration in value.get("_fix_amendments", [])
                 for criterion in registration["criteria"] if criterion.get("kind") == "empirical"
                 and repo in criterion.get("repos", []) and criterion.get("assessment_repo", repo) == repo}
    seen, paths = set(), []
    for item in record["evidence"]:
        workflow.require(isinstance(item, dict) and set(item) in ({"criterion_id", "path", "sha256"},
                         {"criterion_id", "path", "sha256", "operation"})
                         and item.get("criterion_id") in available and item["criterion_id"] not in seen,
                         "Invalid amendment evidence entry")
        evidence = workflow.absolute_file(item["path"], value)
        evidence_record, evidence_sha = capture_artifact(evidence, value, workflow=workflow)
        workflow.require(evidence.is_relative_to(Path(contract).parent) and evidence_sha == item["sha256"],
                         "Amendment evidence changed")
        status = evidence_record.get("status") if isinstance(evidence_record, dict) else None
        workflow.require(status in {"passed", "failed"}, "Amendment check lacks an observed result")
        execution_path = workflow.absolute_file(evidence_record.get("amended_execution_path"), value)
        execution, execution_sha = capture_artifact(execution_path, value, workflow=workflow)
        workflow.require(isinstance(execution, dict), "Invalid amendment execution")
        start_path = workflow.absolute_file(execution.get("phase_start_path"), value)
        start, start_sha = capture_artifact(start_path, value, workflow=workflow)
        phase_id = start.get("phase_id") if isinstance(start, dict) else None
        workflow.require(isinstance(phase_id, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id)
                         and phase_id not in {".", ".."}, "Invalid amendment phase identity")
        end_path = workflow.absolute_file(Path(contract).parent / "telemetry" / (phase_id + "-end.json"), value)
        end, end_sha = capture_artifact(end_path, value, workflow=workflow)
        snapshots = {str(execution_path): {"value": execution, "sha256": execution_sha},
                     str(start_path): {"value": start, "sha256": start_sha},
                     str(end_path): {"value": end, "sha256": end_sha}}
        workflow.proof(value, repo, str(evidence), final, item["criterion_id"], expected_status=status,
                       record_snapshot=evidence_record, execution_snapshots=snapshots)
        if (value.get("autonomy") or {}).get("amendment_operation_binding") is True:
            workflow.require(re.fullmatch(r"auto-amendment-check-[A-Za-z0-9_-]+", phase_id) is not None,
                             "Bound amendment evidence has an invalid operation identity")
        if isinstance(phase_id, str) and re.fullmatch(r"auto-amendment-check-[A-Za-z0-9_-]+", phase_id):
            intent_path = Path(contract).parent / "operations" / (phase_id + "-intent.json")
            workflow.guard_path(intent_path, value)
            workflow.require(workflow.guarded_exists(intent_path, value), "Autonomous amendment intent is missing")
            intent, intent_sha = capture_artifact(intent_path, value, workflow=workflow)
            workflow.require(isinstance(intent, dict), "Invalid autonomous amendment intent")
            operations_dir = Path(contract).parent / "operations"
            binding_paths = [operations_dir / (phase_id + suffix) for suffix in
                             ("-worker-binding.json", "-worker-request.json", "-handoff-complete.json",
                              "-handoff-failure.json")]
            for binding_path in binding_paths:
                workflow.guard_path(binding_path, value)
            request_path = binding_paths[1]
            request = workflow.guarded_load(request_path, value) if workflow.guarded_exists(request_path, value) else {}
            workflow.require(isinstance(request, dict), "Invalid amendment worker request")
            bound = ((value.get("autonomy") or {}).get("amendment_operation_binding") is True
                     or execution.get("controller_binding_required") is True
                     or intent.get("binding_handoff_required") is True or "worker_binding_sha256" in intent
                     or any(workflow.guarded_exists(path, value) for path in
                            (binding_paths[0], *binding_paths[2:])) or "worker_binding_sha256" in request)
            workflow.require(not bound or "operation" in item,
                             "Bound amendment evidence lacks its operation")
            result_path = operations_dir / (phase_id + "-result.json")
            workflow.guard_path(result_path, value)
            if workflow.guarded_exists(result_path, value):
                result, _ = capture_artifact(result_path, value, workflow=workflow)
                workflow.require(isinstance(result, dict) and result.get("intent_sha256") == intent_sha,
                                 "Amendment result intent changed")
                paths.append(str(result_path))
            paths.append(str(intent_path))
        if "operation" in item:
            operation = item["operation"]
            workflow.require(isinstance(operation, dict) and set(operation) == {"id", "artifact_hashes"}
                             and isinstance(operation.get("id"), str)
                             and operation["id"] == phase_id
                             and execution_path == Path(contract).parent / "amendment-checks" / repo / phase_id / "execution-result.json",
                             "Invalid amendment check operation reference")
            seals = operation_seals(contract, value, repo, state_sha, item["criterion_id"], operation["id"], workflow=workflow)
            workflow.require(all(seals.get(path) == snapshot["sha256"] for path, snapshot in snapshots.items()),
                             "Amendment execution changed during validation")
            workflow.require(operation.get("artifact_hashes") == seals, "Amendment check operation changed")
            paths.extend(seals)
        workflow.require(workflow.guarded_sha(evidence, value) == evidence_sha,
                         "Amendment evidence changed during validation")
        seen.add(item["criterion_id"])
        paths.append(str(evidence))
    return paths


def publish(contract, value, repo, state_path, evidence, *, workflow, journal, operations=None):
    """Seal an explicit criterion-to-evidence mapping without replacing prior selections."""
    state_path = workflow.absolute_file(state_path, value)
    workflow.require(isinstance(evidence, dict) and all(isinstance(k, str) and isinstance(v, str)
                     for k, v in evidence.items()), "Invalid amendment evidence mapping")
    state_sha = workflow.guarded_sha(state_path, value)
    operations = {} if operations is None else operations
    workflow.require(isinstance(operations, dict) and set(operations) <= set(evidence), "Invalid amendment operations")
    record = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "state_path": str(state_path),
              "state_sha256": state_sha, "evidence": [
                  {"criterion_id": criterion, "path": path, "sha256": workflow.guarded_sha(path, value),
                   **({"operation": {"id": operations[criterion], "artifact_hashes": operation_seals(
                       contract, value, repo, state_sha, criterion, operations[criterion], workflow=workflow)}}
                      if criterion in operations else {})}
                  for criterion, path in sorted(evidence.items())]}
    validate(contract, value, repo, state_path, record, workflow=workflow)
    output = location(contract, repo, state_sha)
    workflow.guard_path(output, value)
    with workflow.state.open_directory(output.parent, create=True):
        pass
    try:
        journal.publish(output, record, policy_contract=str(contract))
    except FileExistsError:
        workflow.require(workflow.guarded_load(output, value) == record, "Amendment evidence selection already differs")
    return str(output)
