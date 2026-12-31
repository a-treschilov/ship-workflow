"""Collect source-bound mappings for approved criteria added after implementation."""

import fcntl
import importlib.util
import json
import os
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_matrix_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


review = load("autonomous_review")
implementation = load("autonomous_implementation")
proof = load("agent_matrix_refresh_proof")
retry = load("matrix_refresh_retry")
workflow, phase, journal = review.workflow, review.phase, review.journal
runtime = phase.agent_operation.runtime_access


def advance(project_root, contract_path, repo, host, executable, *, verify_models=True):
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Matrix refresh requires absolute project and contract paths")
    value = workflow.contract(str(contract))
    if value.get("workflow") != "fix" or value.get("autonomy") is None or repo not in value["repos"]:
        raise ValueError("Matrix refresh requires an autonomous fix repository")
    operations = contract.parent / "operations"
    runtime.guard(contract, [project, Path(executable), operations, operations / "matrix-refresh-step.lock"])
    with workflow.state.open_directory(operations, create=True) as directory:
        fd = journal.descriptor_paths.open_shared_file("matrix-refresh-step.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                       0o600, dir_fd=directory)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return _advance(project, contract, value, repo, host, executable, verify_models)
        finally:
            os.close(fd)


def _advance(project, contract, value, repo, host, executable, verify_models):
    events = workflow.history(contract.parent / repo, value)
    if not events or events[-1][2].get("status") not in {"implemented", "edited-unverified"}:
        raise ValueError("Matrix refresh requires source before pre-review")
    workflow.validate_history(str(contract), repo)
    state_path, previous = events[-1][1:]
    base_path = workflow.absolute_file(previous.get("matrix_path"), value)
    base = workflow.guarded_load(base_path, value)
    expected = proof.context(contract, value, repo, state_path, previous, base_path, base, workflow=workflow)
    if not expected["missing_criteria"]:
        return {"status": "ready", "matrix_path": str(base_path), "phase_id": None}
    anchor = workflow.state.digest(expected)
    prefix = "auto-matrix-refresh-" + anchor
    limit = value.get("autonomy", {}).get("technical_retries", 0)
    for attempt in range(limit + 1):
        identifier = prefix if attempt == 0 else prefix + "-retry-" + str(attempt)
        operations = contract.parent / "operations"
        task_path = operations / (identifier + "-task.json")
        end_path = contract.parent / "telemetry" / (identifier + "-end.json")
        marker, diagnostic, _, _, _ = retry.paths(contract, identifier)
        runtime.guard(contract, [task_path, end_path, marker, diagnostic])
        if phase.artifact_exists(marker):
            try:
                retry.validate(contract, value, identifier, expected["state_sha256"], workflow=workflow,
                               journal=journal, agent=phase.agent_operation)
            except BlockingIOError:
                return {"status": "running", "phase_id": identifier}
            if attempt == limit:
                return {"status": "blocked", "phase_id": identifier,
                        "reason": "Matrix refresh technical retries exhausted", "technical_retries_limit": limit}
            continue
        if not phase.artifact_exists(end_path):
            if not phase.artifact_exists(task_path):
                if verify_models:
                    review.ensure_models(project, contract, host)
                dispatch = operations / (identifier + "-dispatch.json")
                runtime.guard(contract, [dispatch])
                if phase.artifact_exists(dispatch):
                    declaration, _ = journal.read(dispatch)
                    recorded_prompt = declaration.get("prompt") if isinstance(declaration, dict) else None
                    if recorded_prompt not in proof.response.accepted_prompts(expected):
                        raise ValueError("Existing matrix refresh dispatch differs from its approved input")
                else:
                    recorded_prompt = proof.response.prompt(expected)
                try:
                    worker = phase.start(project, contract, identifier, "matrix-refresh", repo, host, executable,
                                         recorded_prompt)
                except ValueError:
                    if phase.artifact_exists(marker):
                        return {"status": "running", "phase_id": identifier}
                    raise
                return {"status": "running", "phase_id": identifier, "worker_pid": worker["worker_pid"]}
            observation = phase.agent_operation.inspect(operations, identifier)
            if observation["status"] == "absent":
                if phase.artifact_exists(diagnostic):
                    with journal.open_regular(diagnostic) as handle:
                        failure = handle.read()
                    if failure:
                        if not retry.record(contract, value, identifier, expected["state_sha256"],
                                            workflow=workflow, journal=journal):
                            return {"status": "running", "phase_id": identifier}
                        try:
                            retry.validate(contract, value, identifier, expected["state_sha256"], workflow=workflow,
                                           journal=journal, agent=phase.agent_operation)
                        except BlockingIOError:
                            return {"status": "running", "phase_id": identifier}
                        if attempt == limit:
                            return {"status": "blocked", "phase_id": identifier,
                                    "reason": "Matrix refresh technical retries exhausted", "technical_retries_limit": limit}
                        continue
                if verify_models:
                    review.ensure_models(project, contract, host)
                task = phase.agent_operation.load_task(operations, identifier, check_live_role=False)
                recorded_prompt = task.get("prompt")
                if recorded_prompt not in proof.response.accepted_prompts(expected):
                    raise ValueError("Existing matrix refresh task differs from its approved input")
                try:
                    worker = phase.start(project, contract, identifier, "matrix-refresh", repo, host, executable,
                                         recorded_prompt)
                except ValueError:
                    if phase.artifact_exists(marker):
                        return {"status": "running", "phase_id": identifier}
                    raise
                return {"status": "running", "phase_id": identifier, "worker_pid": worker["worker_pid"]}
            if observation["status"] in {"running", "uncertain"}:
                return {"status": ("blocked" if observation.get("binding_status") == "unverified"
                               and observation["status"] == "uncertain" else observation["status"]),
                    "phase_id": identifier,
                    **({"reason": observation["binding_reason"], "observation": observation}
                       if observation.get("binding_status") == "unverified" else {})}
            try:
                phase.agent_operation.require_phase_status(observation, "passed")
                status = "passed"
            except ValueError:
                status = "failed"
            ended = phase.finish(project, contract, identifier, status=status)
            if ended["status"] != "recorded":
                return {"status": ended["status"], "phase_id": identifier}
        end, _ = journal.read(end_path)
        recorded = phase.finish(project, contract, identifier, status=end["status"])
        if recorded["status"] != "recorded":
            return {"status": recorded["status"], "phase_id": identifier}
        observed = recorded["observation"]
        actual = observed.get("agent")
        try:
            raw = json.loads(actual.get("result")) if isinstance(actual, dict) else None
        except (TypeError, ValueError):
            raw = None
        if (isinstance(raw, dict) and set(raw) == {"status", "reason"} and raw["status"] == "blocked"
                and isinstance(raw["reason"], str) and raw["reason"].strip()):
            return {"status": "blocked", "phase_id": identifier, "reason": raw["reason"]}
        if end["status"] == "passed":
            try:
                text = observed["agent"]["result"]
                rows = proof.response.decode(text, {item["id"] for item in expected["missing_criteria"]})
            except (ValueError, TypeError, KeyError):
                rows = None
            if rows is not None:
                output = contract.parent / repo / "matrix-refresh" / identifier / "matrix.json"
                runtime.guard(contract, [output])
                with workflow.state.open_directory(output.parent, create=True):
                    pass
                implementation.publish_once(contract, output, proof.response.extend(base, rows))
                final = workflow.event_manifest(value, repo, previous)
                proof.validate(contract, value, repo, state_path, previous, output, identifier, final, workflow=workflow)
                return {"status": "ready", "phase_id": identifier, "matrix_path": str(output)}
        if attempt == limit:
            return {"status": "blocked", "phase_id": identifier, "reason": "Matrix refresh technical retries exhausted",
                    "technical_retries_limit": limit}
    raise ValueError("Matrix refresh retry selection failed")
