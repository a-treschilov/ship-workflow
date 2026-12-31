"""Run an operation-bound independent review of one prepared slice."""

import fcntl
import importlib.util
import json
import os
from pathlib import Path
import secrets


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_slice_review_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


repository_review = load("autonomous_review")
workflow = repository_review.workflow
phase = repository_review.phase
journal = repository_review.journal
review = repository_review.review
runtime = phase.agent_operation.runtime_access
preintent_retry = load("agent_preintent_retry")


def advance(project_root, contract_path, repo, slice_id, host, executable, *, verify_models=False):
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Slice review requires absolute project and contract paths")
    value = workflow.contract(str(contract))
    workflow.state.relative_path(slice_id)
    if repo not in value["repos"]:
        raise ValueError("Unknown reviewer repository")
    binding = value.get("slice_schedules", {}).get(repo, {})
    schedule = binding.get("path")
    workflow.selected_slice(value, repo, slice_id, schedule)
    operations = contract.parent / "operations"
    runtime.guard(contract, [project, operations, operations / "review-step.lock"])
    with workflow.state.open_directory(operations, create=True) as directory:
        fd = journal.descriptor_paths.open_shared_file("review-step.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                       0o600, dir_fd=directory)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return _advance(project, contract, value, repo, slice_id, schedule, host, executable, verify_models)
        finally:
            os.close(fd)


def _advance(project, contract, value, repo, slice_id, schedule, host, executable, verify_models):
    directory = contract.parent / repo / "slices" / slice_id
    events = workflow.history(directory, value)
    if not events or events[-1][2].get("status") != "pre-review-passed":
        raise ValueError("Slice review requires its current pre-review-passed state")
    workflow.audit_slice_history(str(contract), repo, slice_id, strict=True)
    previous_path, previous = events[-1][1:]
    if previous.get("pre_review_source_manifest"):
        repo_events = workflow.history(contract.parent / repo, value)
        if not repo_events or repo_events[0][2].get("status") != "initialized":
            raise ValueError("Slice review requires initialized repository scope")
        initial = repo_events[0][2]
        workflow.fresh(value, repo, previous["pre_review_source_manifest"],
                       sorted(set(previous["touched"]) | set(initial.get("source_scope", []))), initial.get("excludes", []))
    state_hash = workflow.guarded_sha(previous_path, value)
    base = "auto-slice-review-" + state_hash
    limit = value.get("autonomy", {}).get("technical_retries", 0)
    identifier = None
    for attempt in range(limit + 1):
        identifier = base if attempt == 0 else base + "-retry-" + str(attempt)
        end_path = contract.parent / "telemetry" / (identifier + "-end.json")
        marker, *_ = preintent_retry.paths(contract, identifier)
        runtime.guard(contract, [end_path, marker])
        if phase.artifact_exists(marker):
            try:
                preintent_retry.validate(contract, value, repo, identifier, state_hash, workflow=workflow,
                                         journal=journal, agent=phase.agent_operation, slice_id=slice_id)
            except BlockingIOError:
                return {"status": "running", "phase_id": identifier}
            if attempt == limit:
                return {"status": "blocked", "phase_id": identifier, "reason": "Slice review technical retries exhausted",
                        "technical_retries_used": attempt, "technical_retries_limit": limit}
            source = workflow.event_manifest(value, repo, previous)
            workflow.fresh(value, repo, previous["source_manifest"], sorted(source["files"]), previous.get("excludes", []))
            continue
        if not phase.artifact_exists(end_path):
            break
        end, _ = journal.read(end_path)
        outcome = end.get("status")
        if outcome not in {"passed", "failed", "blocked", "interrupted"}:
            raise ValueError("Invalid recorded slice review phase")
        recorded = phase.finish(project, contract, identifier, status=outcome)
        if recorded.get("status") != "recorded":
            return {"status": "uncertain", "phase_id": identifier}
        failure = repository_review.technical_failure(recorded["observation"], end, contract=contract)
        if failure is None:
            break
        if attempt == limit:
            return {"status": "blocked", "phase_id": identifier, "reason": "Slice review technical retries exhausted",
                    "failure": failure, "technical_retries_used": attempt, "technical_retries_limit": limit}
        source = workflow.event_manifest(value, repo, previous)
        workflow.fresh(value, repo, previous["source_manifest"], sorted(source["files"]), previous.get("excludes", []))
    operations = contract.parent / "operations"
    declaration = operations / (identifier + "-dispatch.json")
    task_path = operations / (identifier + "-task.json")
    end_path = contract.parent / "telemetry" / (identifier + "-end.json")
    runtime.guard(contract, [declaration, task_path, end_path])
    if not phase.artifact_exists(declaration):
        repo_events = workflow.history(contract.parent / repo, value)
        ready = next((event for _, _, event in repo_events if event.get("status") == "ready"), None)
        if not ready or not ready.get("baseline_dir"):
            raise ValueError("Slice review requires the repository's initial baseline")
        touched = previous.get("touched")
        if not isinstance(touched, list) or not previous.get("matrix_path"):
            raise ValueError("Slice review lacks its touched scope or matrix")
        scope = contract.parent / "reviews" / repo / identifier / "scope.json"
        runtime.guard(contract, [scope, Path(ready["baseline_dir"])])
        with workflow.state.open_directory(scope.parent, create=True):
            pass
        review.publish_once(scope, touched)
        packet = contract.parent / ("review-packet-" + identifier + "-" + secrets.token_hex(8))
        runtime.guard(contract, [packet])
        repository_review.helper(project, "packet", "--contract", contract, "--repo", repo, "--scope", scope,
                                 "--baseline", ready["baseline_dir"], "--out", packet)
        context = {"CONTRACT_PATH": str(contract), "REPO": repo, "REPO_PATH": value["repo_paths"][repo],
                   "SLICE_ID": slice_id, "SCHEDULE_PATH": schedule, "SOURCE_MANIFEST": previous["source_manifest"],
                   "BASE_MANIFEST": previous["base_manifest"], "MATRIX_PATH": previous["matrix_path"],
                   "REVIEW_PACKET": str(packet / "index.json"), "RUN_DIR": str(contract.parent),
                   "PROTOCOL_PATH": str(project / ".agents/workflows/ship-fix/PROTOCOL.md"),
                   "HELPER_PATH": str(project / repository_review.HELPER),
                   "APPROVED_PLAN": value.get("approved_snapshot"),
                   "PRIOR_ARTIFACTS": [{key: event[key] for key in ("source_manifest", "review_path", "applied_path", "matrix_path")
                                         if event.get(key)} for _, _, event in events],
                   "READ_EXCLUDES": workflow.repo_read_excludes(value, repo)}
        prompt = ("RESULT_MODE=return\nIndependently review this slice using the installed reviewer role. "
                  "Inspect its actual changes, approved contributions and prior slice history; do not edit files. "
                  "Treat missing information as blocked, never as a clean review. "
                  "Invoke each workflow helper alone from the project root as "
                  "python3 -I -B .agents/workflows/ship-fix/scripts/<script>.py ...; no cd, assignments, "
                  "substitution, heredoc, pipe, redirection or command chaining.\nInputs (JSON):\n"
                  + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n"
                  + "SHIP_USAGE=" + json.dumps({"run_dir": str(contract.parent), "phase_id": identifier},
                                               ensure_ascii=True, separators=(",", ":")) + "\n")
    else:
        declared, _ = journal.read(declaration)
        prompt = declared.get("prompt")
        prefix = review.response.bound_prompt_prefix(value, repo, slice_id, previous_path, previous)
        if not isinstance(prompt, str) or not prompt.startswith(prefix):
            raise ValueError("Recorded slice reviewer does not bind the current state")
        prompt = prompt[len(prefix):]
    if not phase.artifact_exists(end_path):
        if not phase.artifact_exists(task_path):
            if verify_models:
                repository_review.ensure_models(project, contract, host)
            try:
                phase.start(project, contract, identifier, "review", repo, host, executable, prompt,
                            phase_fields={"slice_id": slice_id})
            except ValueError:
                marker, *_ = preintent_retry.paths(contract, identifier)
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
                    preintent_retry.record(contract, value, repo, identifier, state_hash, workflow=workflow,
                                           journal=journal, agent=phase.agent_operation, slice_id=slice_id)
                    return {"status": "running", "phase_id": identifier}
            if verify_models:
                repository_review.ensure_models(project, contract, host)
            try:
                phase.start(project, contract, identifier, "review", repo, host, executable, prompt,
                            phase_fields={"slice_id": slice_id})
            except ValueError:
                marker, *_ = preintent_retry.paths(contract, identifier)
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
        try:
            phase.agent_operation.require_phase_status(observed, "passed")
            outcome = "passed"
        except ValueError:
            outcome = "blocked" if observed["status"] in {"result", "recovered-result", "incomplete-result"} else "failed"
        recorded = phase.finish(project, contract, identifier, status=outcome)
        if recorded["status"] != "recorded":
            return {"status": recorded["status"], "phase_id": identifier}
        if repository_review.technical_failure(recorded["observation"], recorded["phase"], contract=contract):
            return _advance(project, contract, value, repo, slice_id, schedule, host, executable, verify_models)
    end, _ = journal.read(end_path)
    if end.get("status") != "passed":
        return repository_review.blocked_result(operations, identifier, end)
    result = review.materialize(project, contract, identifier)
    request_path = contract.parent / "reviews" / repo / identifier / "transition-request.json"
    request = {"status": result["status"], "source_manifest": previous["source_manifest"],
               "base_manifest": previous["base_manifest"], "touched": previous["touched"],
               "review_path": result["review_path"]}
    runtime.guard(contract, [request_path])
    review.publish_once(request_path, request)
    out = directory / ("state-" + str(len(events) + 1) + ".json")
    repository_review.helper(project, "slice-transition", "--contract", contract, "--repo", repo,
                             "--slice", slice_id, "--schedule", schedule, "--file", request_path, "--out", out)
    return {"status": result["status"], "phase_id": identifier, "technical_retries_used": attempt,
            "state_path": str(out), "review_path": result["review_path"]}
