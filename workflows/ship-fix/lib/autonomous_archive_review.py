"""Obtain a source-bound independent inventory of the entire approved plan."""

import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import time
from datetime import datetime, timezone


def load(name):
    spec = importlib.util.spec_from_file_location("ship_archive_review_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


review = load("autonomous_review")
coverage = load("archive_coverage")
preparation = load("archive_preparation")
indexes = load("archive_indexes")
index_review = load("autonomous_index_review")
phase, workflow, journal = review.phase, review.workflow, review.journal
runtime = phase.agent_operation.runtime_access


def decode(text):
    if not isinstance(text, str):
        raise ValueError("Whole-plan checker response must be JSON")
    text = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", text, flags=re.DOTALL | re.IGNORECASE)
    try:
        result = json.loads(fenced.group(1) if fenced else text)
    except (ValueError, TypeError) as error:
        raise ValueError("Whole-plan checker response must be JSON") from error
    if not isinstance(result, dict):
        raise ValueError("Whole-plan checker response must be an object")
    return result


def bound_context(contract, value, certificate_hash, criteria):
    return {"CONTRACT_PATH": str(contract), "APPROVED_PLAN": value["approved_snapshot"],
               "PLAN_SHA256": value["plan_sha256"], "COMPLETION_PATH": str(contract.parent / "completion.json"),
               "COMPLETION_SHA256": certificate_hash, "VERIFIED_CRITERION_IDS": sorted(criteria),
               "REPOSITORIES": value["repo_paths"],
               "READ_EXCLUDES": {repo: workflow.repo_read_excludes(value, repo) for repo in value["repos"]},
               "READ_POLICY": [{"root": root, "excludes": list(paths)} for root, paths in workflow.read_policy(value)]}


def binding_marker(context):
    return "ARCHIVE_BINDING_JSON=" + json.dumps(context, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def coverage_path(contract, identifier, record):
    journal.validate_identifier(identifier)
    return Path(contract).parent / "archive" / (identifier + "-" + workflow.state.digest(record) + ".json")


def scope_marker(contract, value):
    path = Path(contract).parent / "run.json"
    workflow.guard_path(path, value)
    metadata, digest = journal.read(path)
    if (not isinstance(metadata, dict) or metadata.get("run_id") != value["run_id"]
            or metadata.get("workflow") != "ship" or not isinstance(metadata.get("description"), str)
            or not metadata["description"].strip()):
        raise ValueError("Invalid original ship request metadata")
    context = {"run_sha256": digest, "original_request": metadata["description"]}
    return "ARCHIVE_SCOPE_JSON=" + json.dumps(context, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def prompt_for(contract, value, certificate_hash, criteria, identifier):
    context = bound_context(contract, value, certificate_hash, criteria)
    return ("RESULT_MODE=archive-coverage\nIndependently inspect the entire approved plan and completion evidence. "
            "Use the exact original user request in ARCHIVE_SCOPE_JSON to determine the selected scope. "
            "Inventory every mandatory whole-plan requirement, including work outside that scope. "
            "Never infer completion from a scoped certificate. Return a JSON object with schema_version 2, "
            "plan_sha256, certificate_sha256, whole_plan_inspected true, selected_scope_inspected true, and "
            "requirements: a nonempty array of {excerpt, status, criterion_ids, reason, selected}. "
            "Set selected to true exactly when the user's request includes that requirement; if the request asks "
            "for the whole plan, every mandatory requirement is selected. For a named item or next/continue request, "
            "use the frozen contract and request together to identify the selected item; do not guess if its scope "
            "cannot be established. Each excerpt is exact text from the plan; status is verified "
            "only when the listed verified criteria actually prove the requirement, otherwise pending. "
            "Read only; do not modify files. If unable to inspect, return {status: blocked, reason: ...}.\n"
            "Invoke each workflow helper alone from the project root as "
            "python3 -I -B .agents/workflows/ship-fix/scripts/<script>.py ...; no cd, assignments, "
            "substitution, heredoc, pipe, redirection or command chaining.\n"
            "Inputs (JSON):\n" + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n"
            + "ARCHIVE_SCOPE_VERSION=2\n"
            + scope_marker(contract, value) + "\n"
            + binding_marker(context) + "\n"
            + "SHIP_USAGE=" + json.dumps({"run_dir": str(contract.parent), "phase_id": identifier},
                                         ensure_ascii=True, separators=(",", ":")) + "\n")


def inputs(contract, verify_completion, *, inherited_policy=(), expected_contract_sha256=None):
    value = workflow.contract(str(contract), inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    if value.get("workflow") != "ship" or value.get("autonomy") is None:
        raise ValueError("Whole-plan review requires an autonomous ship contract")
    certificate_path = contract.parent / "completion.json"
    runtime.guard(contract, [certificate_path, Path(value["approved_snapshot"])], inherited_policy=inherited_policy,
                  expected_sha256=expected_contract_sha256)
    verified = verify_completion(contract, value)
    valid_status = (isinstance(verified, dict) and (verified.get("status") == "blocked" and verified.get("stage") == "archive"
                    or verified.get("status") == "completed" and verified.get("archive_status") == "not-archived"))
    if not valid_status or verified.get("certificate_path") != str(certificate_path):
        raise ValueError("Whole-plan review requires a revalidated completion certificate")
    certificate = workflow.guarded_load(workflow.absolute_file(certificate_path, value), value)
    certificate_hash = workflow.guarded_sha(certificate_path, value)
    criteria = coverage.certified_criteria(contract, value, certificate, workflow=workflow)
    plan = workflow.state.capture_bytes(workflow.absolute_file(value["approved_snapshot"], value)).decode("utf-8")
    return value, certificate_hash, criteria, plan


def scope_status(contract, value, certificate_hash):
    """Revalidate a completed selected scope without trusting a mutable status file."""
    contract = Path(contract)
    root = contract.parent
    pointer_path = root / "archive/scope-completion.json"
    workflow.guard_path(pointer_path, value)
    if not phase.artifact_exists(pointer_path):
        return None
    pointer, _ = journal.read(pointer_path)
    if (not isinstance(pointer, dict) or set(pointer) != {"schema_version", "run_id", "certificate_sha256",
                                                           "report_path", "report_sha256"}
            or type(pointer.get("schema_version")) is not int or pointer["schema_version"] != 1
            or pointer.get("run_id") != value["run_id"]
            or pointer.get("certificate_sha256") != certificate_hash or not isinstance(pointer.get("report_path"), str)):
        raise ValueError("Invalid scoped completion binding")
    report_path = Path(pointer["report_path"])
    if report_path.parent != root / "archive" or not report_path.name.startswith("auto-archive-check-"):
        raise ValueError("Scoped completion report must be run-local")
    workflow.guard_path(report_path, value)
    record, report_hash = journal.read(report_path)
    if (report_hash != pointer.get("report_sha256") or not isinstance(record, dict)
            or type(record.get("schema_version")) is not int or record["schema_version"] != 1
            or record.get("run_id") != value["run_id"]
            or not isinstance(record.get("phase_id"), str) or coverage_path(contract, record["phase_id"], record) != report_path
            or not isinstance(record.get("artifact_hashes"), dict)):
        raise ValueError("Scoped completion report changed")
    identifier = record["phase_id"]
    start_path, end_path = (root / "telemetry" / (identifier + suffix) for suffix in ("-start.json", "-end.json"))
    operations = root / "operations"
    declaration_path, task_path = (operations / (identifier + suffix) for suffix in ("-dispatch.json", "-task.json"))
    for path in (start_path, end_path, declaration_path, task_path, root / "run.json"):
        workflow.guard_path(path, value)
    start, start_hash = journal.read(start_path)
    end, _ = journal.read(end_path)
    if (not isinstance(start, dict) or not isinstance(end, dict) or start.get("event") != "phase-start"
            or end.get("event") != "phase-end" or start.get("phase") != "checker" or end.get("phase") != "checker"
            or start.get("phase_id") != identifier or end.get("phase_id") != identifier
            or any(start.get(key) != value[key] or end.get(key) != value[key] for key in ("run_id", "workflow"))
            or start.get("repo") is not None or end.get("repo") is not None
            or start.get("slice_id") is not None or end.get("slice_id") is not None or end.get("status") != "passed"
            or workflow.timestamp(start.get("at")) > workflow.timestamp(end.get("at"))
            or end.get("start_sha256") != start_hash):
        raise ValueError("Scoped completion checker phase is invalid")
    task = phase.agent_operation.load_task(operations, identifier, check_live_role=False)
    declaration, _ = journal.read(declaration_path)
    phase.agent_operation.validate_dispatch(task, declaration, start)
    operation_paths = workflow.agent_operation_seals(str(contract), value, end)
    if not operation_paths:
        raise ValueError("Scoped completion checker lacks operation evidence")
    observed = phase.agent_operation.inspect(operations, identifier, recorded_end=end)
    actual = observed.get("agent")
    if (observed.get("status") not in {"result", "recovered-result"} or not isinstance(actual, dict)
            or actual.get("status") != "completed" or actual.get("session_id") != end.get("agent_id")
            or task.get("role") != "plan-checker" or task.get("session_id") is not None
            or decode(actual.get("result")) != record.get("report")):
        raise ValueError("Scoped completion differs from its independent checker")
    workflow.require_independent_checker(value, actual["session_id"])
    certificate_path = root / "completion.json"
    certificate = workflow.guarded_load(workflow.absolute_file(certificate_path, value), value)
    if workflow.timestamp(certificate.get("at")) > workflow.timestamp(start["at"]):
        raise ValueError("Scoped completion checker predates the certificate")
    criteria = coverage.certified_criteria(contract, value, certificate, workflow=workflow)
    context = bound_context(contract, value, certificate_hash, criteria)
    prompt = task.get("prompt")
    if (not isinstance(prompt, str) or not prompt.startswith("RESULT_MODE=archive-coverage\n")
            or prompt.splitlines().count(binding_marker(context)) != 1
            or prompt.splitlines().count("ARCHIVE_SCOPE_VERSION=2") != 1
            or prompt.splitlines().count(scope_marker(contract, value)) != 1):
        raise ValueError("Scoped completion checker lacks bound inputs")
    plan = workflow.state.capture_bytes(workflow.absolute_file(value["approved_snapshot"], value)).decode("utf-8")
    result = coverage.validate(record["report"], plan, value["plan_sha256"], certificate_hash, criteria)
    if (result.get("status") != "scope-complete" or record.get("result") != result
            or record.get("verified_criteria") != sorted(criteria)):
        raise ValueError("Scoped completion does not prove the selected scope")
    seals = record["artifact_hashes"]
    required = {str(contract): workflow.guarded_sha(contract, value), str(certificate_path): certificate_hash,
                str(root / "run.json"): workflow.guarded_sha(root / "run.json", value),
                value["approved_snapshot"]: value["plan_sha256"], str(start_path): start_hash,
                str(end_path): workflow.guarded_sha(end_path, value)}
    for artifact in operation_paths:
        required[artifact] = workflow.guarded_sha(artifact, value)
    if any(seals.get(artifact) != digest for artifact, digest in required.items()):
        raise ValueError("Scoped completion does not seal its evidence")
    for artifact, digest in seals.items():
        if not isinstance(artifact, str) or not Path(artifact).is_absolute() or not isinstance(digest, str):
            raise ValueError("Invalid scoped completion evidence seal")
        workflow.guard_path(artifact, value)
        if indexes.pinned_sha(artifact, state=workflow.state) != digest:
            raise ValueError("Scoped completion evidence changed")
    workflow.guard_path(value["plan_path"], value)
    if (indexes.pinned_sha(value["plan_path"], state=workflow.state) != value["plan_sha256"]
            or journal.read(pointer_path)[0] != pointer or journal.read(report_path)[1] != report_hash):
        raise ValueError("Scoped completion changed during verification")
    return {"status": "completed", "archive_status": "not-archived", "certificate_path": str(certificate_path),
            "assessment_path": str(report_path), "pending_requirements": result["pending_requirements"]}


def advance(project_root, contract_path, host, executable, *, verify_models=True, verify_completion,
            inherited_policy=(), expected_contract_sha256=None):
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Whole-plan review requires absolute project and contract paths")
    operations = contract.parent / "operations"
    runtime.guard(contract, [project, Path(executable), operations, operations / "archive-review-step.lock"],
                  inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    with workflow.state.open_directory(operations, create=True) as directory:
        fd = journal.descriptor_paths.open_shared_file("archive-review-step.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                       0o600, dir_fd=directory)
        try:
            deadline = journal.autonomous_deadline(str(contract), inherited_policy=inherited_policy,
                                                   expected_contract_sha256=expected_contract_sha256)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if deadline is not None and datetime.now(timezone.utc) >= deadline:
                        return {"status": "blocked", "stage": "archive-coverage",
                                "reason": "Autonomous deadline reached while waiting for whole-plan review"}
                    time.sleep(.05)
            return _advance(project, contract, host, executable, verify_models, verify_completion,
                            inherited_policy=inherited_policy, expected_contract_sha256=expected_contract_sha256)
        finally:
            os.close(fd)


def _advance(project, contract, host, executable, verify_models, verify_completion, *, inherited_policy=(), expected_contract_sha256=None):
    def read_inputs():
        return inputs(contract, verify_completion, inherited_policy=inherited_policy,
                      expected_contract_sha256=expected_contract_sha256)
    value, certificate_hash, criteria, plan = read_inputs()
    operations = contract.parent / "operations"
    limit = value.get("autonomy", {}).get("technical_retries", 0)
    attempt_paths = []
    for attempt in range(limit + 1):
        identifier = "auto-archive-check-" + certificate_hash + ("-retry-" + str(attempt) if attempt else "")
        end_path = contract.parent / "telemetry" / (identifier + "-end.json")
        task_path = operations / (identifier + "-task.json")
        declaration_path = operations / (identifier + "-dispatch.json")
        runtime.guard(contract, [project, Path(executable), operations, end_path, task_path, declaration_path],
                      inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
        prompt = prompt_for(contract, value, certificate_hash, criteria, identifier)
        if phase.artifact_exists(declaration_path):
            declaration, _ = journal.read(declaration_path)
            saved = declaration.get("prompt") if isinstance(declaration, dict) else None
            marker = binding_marker(bound_context(contract, value, certificate_hash, criteria))
            if (not isinstance(saved, str) or not saved.startswith("RESULT_MODE=archive-coverage\n")
                    or saved.splitlines().count(marker) != 1):
                raise ValueError("Recorded whole-plan checker dispatch differs from its bound inputs")
            prompt = saved
        if not phase.artifact_exists(end_path):
            if not phase.artifact_exists(task_path):
                if verify_models:
                    review.ensure_models(project, contract, host)
                worker = phase.start(project, contract, identifier, "checker", None, host, executable, prompt)
                return {"status": "running", "stage": "archive-coverage", "phase_id": identifier,
                        "worker_pid": worker["worker_pid"]}
            observed = phase.agent_operation.inspect(operations, identifier)
            if observed["status"] in {"running", "uncertain"}:
                return {"status": ("blocked" if observed.get("binding_status") == "unverified" and observed["status"] == "uncertain" else observed["status"]), "stage": "archive-coverage", "phase_id": identifier,
                        **({"reason": observed["binding_reason"], "observation": observed}
                           if observed.get("binding_status") == "unverified" else {})}
            if observed["status"] == "absent":
                if verify_models:
                    review.ensure_models(project, contract, host)
                worker = phase.start(project, contract, identifier, "checker", None, host, executable, prompt)
                return {"status": "running", "stage": "archive-coverage", "phase_id": identifier,
                        "worker_pid": worker["worker_pid"]}
            try:
                phase.agent_operation.require_phase_status(observed, "passed")
                outcome = "passed"
            except ValueError:
                outcome = "blocked" if observed["status"] in {"result", "recovered-result", "incomplete-result"} else "failed"
            closed = phase.finish(project, contract, identifier, status=outcome)
            if closed.get("status") != "recorded":
                return {"status": closed["status"], "stage": "archive-coverage", "phase_id": identifier}
        boundary, _ = journal.read(end_path)
        closed = phase.finish(project, contract, identifier, status=boundary["status"])
        if closed.get("status") != "recorded":
            return {"status": closed["status"], "stage": "archive-coverage", "phase_id": identifier}
        operation_paths = workflow.agent_operation_seals(str(contract), value, boundary)
        if not operation_paths:
            raise ValueError("Whole-plan checker lacks sealed operation evidence")
        attempt_paths.extend([str(contract.parent / "telemetry" / (identifier + "-start.json")),
                              str(end_path), *operation_paths])
        observed = closed.get("observation", {})
        actual = observed.get("agent")
        if observed.get("status") in {"result", "recovered-result"} and isinstance(actual, dict):
            try:
                report = decode(actual.get("result"))
            except (ValueError, TypeError):
                report = None
            if (isinstance(report, dict) and isinstance(report.get("status"), str)
                    and report["status"] in {"blocked", "interrupted", "failed"}):
                reason = report.get("reason")
                if isinstance(reason, str) and reason.strip():
                    return {"status": "blocked", "stage": "archive-coverage", "phase_id": identifier, "reason": reason}
            if boundary.get("status") == "passed" and isinstance(report, dict):
                task = phase.agent_operation.load_task(operations, identifier, check_live_role=False)
                if task.get("prompt") != prompt or task.get("role") != "plan-checker" or task.get("session_id") is not None:
                    raise ValueError("Whole-plan checker task differs from its bound inputs")
                if actual.get("status") != "completed" or actual.get("session_id") != boundary.get("agent_id"):
                    raise ValueError("Whole-plan checker identity differs from its operation")
                workflow.require_independent_checker(value, actual["session_id"])
                current, current_hash, current_criteria, current_plan = read_inputs()
                if current_hash != certificate_hash or current_criteria != criteria or current_plan != plan:
                    raise ValueError("Whole-plan inputs changed during checker operation")
                try:
                    result = coverage.validate(report, plan, current["plan_sha256"], certificate_hash, criteria)
                    if result["status"] == "pending" and report.get("schema_version") == 1 and attempt < limit:
                        continue
                    if (result["status"] == "scope-complete"
                            and (task["prompt"].splitlines().count("ARCHIVE_SCOPE_VERSION=2") != 1
                                 or task["prompt"].splitlines().count(scope_marker(contract, current)) != 1)):
                        raise ValueError("Checker task did not inspect the selected scope")
                except ValueError as error:
                    if attempt < limit:
                        continue
                    return {"status": "blocked", "stage": "archive-coverage", "phase_id": identifier,
                            "reason": "Whole-plan checker technical retries exhausted: " + str(error),
                            "technical_retries_used": attempt, "technical_retries_limit": limit}
                record = {"schema_version": 1, "run_id": value["run_id"], "phase_id": identifier,
                          "report": report, "result": result, "verified_criteria": sorted(criteria),
                          "technical_retries_used": attempt, "technical_retries_limit": limit,
                          "artifact_hashes": workflow.seal_files([str(contract), str(contract.parent / "completion.json"),
                              str(contract.parent / "run.json"), current["approved_snapshot"], *attempt_paths], current)}
                output = coverage_path(contract, identifier, record)
                runtime.guard(contract, [output], inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
                final, final_hash, final_criteria, final_plan = read_inputs()
                if final_hash != certificate_hash or final_criteria != criteria or final_plan != plan:
                    raise ValueError("Whole-plan inputs changed during publication")
                workflow.check_seals(record["artifact_hashes"], final)
                with workflow.state.open_directory(output.parent, create=True):
                    pass
                review.review.publish_once(output, record)
                if result["status"] == "scope-complete":
                    pointer_path = contract.parent / "archive/scope-completion.json"
                    runtime.guard(contract, [pointer_path], inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
                    pointer = {"schema_version": 1, "run_id": value["run_id"], "certificate_sha256": certificate_hash,
                               "report_path": str(output), "report_sha256": workflow.guarded_sha(output, final)}
                    try:
                        journal.publish(pointer_path, pointer, policy_contract=str(contract), inherited_policy=inherited_policy,
                                        expected_contract_sha256=expected_contract_sha256)
                    except FileExistsError:
                        existing, _ = journal.read(pointer_path)
                        if existing != pointer:
                            raise ValueError("Scoped completion already refers to different evidence")
                    return scope_status(contract, final, certificate_hash)
                staged = {}
                if result["status"] == "ready":
                    try:
                        staged = preparation.stage(project, contract, final, certificate_hash, criteria, plan,
                                                   output, record, workflow=workflow, journal=journal)
                        active = index_review.active_operation(contract, final, certificate_hash)
                        if active is not None:
                            return {**staged, **active, "assessment_path": str(output),
                                    "certificate_path": str(contract.parent / "completion.json")}
                        staged.update(indexes.stage(project, contract, final, staged["preparation_path"],
                                                    workflow=workflow, journal=journal))
                        def verify_ready():
                            _, digest, accepted, approved = read_inputs()
                            if digest != certificate_hash or accepted != criteria or approved != plan:
                                raise ValueError("Whole-plan inputs changed during index review")
                        selected = index_review.advance(project, contract, final, certificate_hash,
                            staged["preparation_path"], staged["indexes_path"], host, executable,
                            refresh=lambda: indexes.stage(project, contract, final, staged["preparation_path"],
                                                          workflow=workflow, journal=journal),
                            verify_ready=verify_ready, verify_models=verify_models)
                        return {**staged, **selected, "pending_requirements": [], "assessment_path": str(output),
                                "certificate_path": str(contract.parent / "completion.json")}
                    except (ValueError, OSError) as error:
                        return {"status": "blocked", "stage": "archive", "phase_id": identifier,
                                "reason": "Archive preparation failed: " + str(error), "assessment_path": str(output),
                                "certificate_path": str(contract.parent / "completion.json")}
                return {"status": "blocked", "stage": "archive", "phase_id": identifier,
                        "reason": ("Whole-plan requirements remain pending" if result["status"] == "pending"
                                   else "Archive prepared; publication and index updates are pending"),
                        "pending_requirements": result["pending_requirements"],
                        "technical_retries_used": attempt, "technical_retries_limit": limit,
                        "assessment_path": str(output), "certificate_path": str(contract.parent / "completion.json"),
                        **staged}
        if attempt == limit:
            return {"status": "blocked", "stage": "archive-coverage", "phase_id": identifier,
                    "reason": "Whole-plan checker technical retries exhausted",
                    "technical_retries_used": attempt, "technical_retries_limit": limit}
    raise ValueError("Whole-plan checker retry selection failed")
