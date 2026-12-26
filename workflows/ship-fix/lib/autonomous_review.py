"""Advance one repository's independent review without relying on a chat session.

This is one lifecycle step, not the run supervisor. The caller must invoke it
again after a running operation and handle blockers and run-wide stopping policy.
"""

import fcntl
import importlib.util
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys


# The helper must be shared even when this file is loaded through multiple aliases.
# Key it by installation path so independently installed snapshots stay isolated.
import _imp

_loader_path = Path(__file__).resolve().with_name("module_loader.py")
_loader_key = "ship_module_loader:" + str(_loader_path)
_imp.acquire_lock()
try:
    _loader = sys.modules.get(_loader_key)
    if _loader is None:
        _loader_spec = importlib.util.spec_from_file_location(_loader_key, _loader_path)
        _loader = importlib.util.module_from_spec(_loader_spec)
        _loader_spec.loader.exec_module(_loader)
        sys.modules[_loader_key] = _loader
finally:
    _imp.release_lock()


def load(name):
    path = Path(__file__).with_name(name + ".py")
    return _loader.load("ship_auto_" + name, path)


phase = load("agent_phase")
review = load("agent_review")
workflow = review.workflow
journal = phase.journal
preintent_retry = load("agent_preintent_retry")
HELPER = ".agents/workflows/ship-fix/scripts/ship_state.py"
MODELS = ".agents/workflows/ship-fix/scripts/agent_models.py"


def helper(project, *args, access_binding=None):
    argv = [sys.executable, "-I", "-B", HELPER, *map(str, args)]
    options = {}
    active = phase.agent_operation.runtime_access.state.controller_binding.current()
    if active is not None:
        if access_binding is not None and access_binding != active:
            raise ValueError("Helper access binding differs from the active controller")
        access_binding = active
    if access_binding is not None:
        if access_binding["contract_sha256"] is None:
            raise ValueError("Helper access binding needs a selected contract hash")
        argv.append("--access-binding-stdin")
        options["input"] = json.dumps(access_binding)
    result = subprocess.run(argv, cwd=project, capture_output=True, text=True, errors="replace", **options)
    if result.returncode:
        raise ValueError("Review helper failed: " + result.stderr.strip())
    return result.stdout


def prompt_for(project, contract, value, repo, previous, packet, events, identifier):
    history = [{key: event[key] for key in ("source_manifest", "review_path", "applied_path", "matrix_path")
                if event.get(key)} for _, _, event in events]
    context = {"CONTRACT_PATH": str(contract), "REPO": repo, "REPO_PATH": value["repo_paths"][repo],
               "RUN_DIR": str(contract.parent), "PROTOCOL_PATH": str(project / ".agents/workflows/ship-fix/PROTOCOL.md"),
               "HELPER_PATH": str(project / HELPER), "REVIEW_PACKET": str(packet / "index.json"),
               "SCOPE_FILES": previous["scope_path"], "BASELINE_DIR": previous["baseline_dir"],
               "SOURCE_MANIFEST": previous["source_manifest"], "MATRIX_PATH": previous["matrix_path"],
               "DELIVERABLE_MANIFEST": previous.get("deliverable_manifest_path"),
               "APPROVED_PLAN": value.get("approved_snapshot"), "PRIOR_ARTIFACTS": history,
               "READ_EXCLUDES": workflow.repo_read_excludes(value, repo)}
    return ("RESULT_MODE=return\nIndependently review this repository using the installed reviewer role. "
            "Read the protocol, contract, review rubric and packet; inspect the actual scoped changes and prior "
            "review artifacts. Return the JSON envelope required by the reviewer role. "
            "Do not edit files. Treat missing information as blocked, never as a clean review.\n"
            "Invoke each workflow helper alone from the project root as "
            "python3 -I -B .agents/workflows/ship-fix/scripts/<script>.py ...; no cd, assignments, "
            "substitution, heredoc, pipe, redirection or command chaining.\n"
            "Inputs (JSON):\n" + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n"
            + "SHIP_USAGE=" + json.dumps({"run_dir": str(contract.parent), "phase_id": identifier},
                                         ensure_ascii=True, separators=(",", ":")) + "\n")


def ensure_models(project, contract, host, *, inherited_policy=(), expected_contract_sha256=None):
    """Refresh managed role adapters before a fresh noninteractive dispatch."""
    roles = ("implementer", "reviewer", "plan-checker", "slicer")
    paths = [project / MODELS, project / ".agents/agent-models.yaml",
             *(project / ".agents/platforms" / platform / "roles.json" for platform in ("codex", "claude")),
             *(project / ".agents/roles" / (role + ".md") for role in roles),
             *(project / (".codex/agents" if host == "codex" else ".claude/agents")
               / (role + (".toml" if host == "codex" else ".md")) for role in roles)]
    def guard():
        phase.agent_operation.runtime_access.guard(contract, paths, inherited_policy=inherited_policy,
                                                   expected_sha256=expected_contract_sha256)
    guard()
    env = os.environ.copy()
    env.pop("SHIP_ROOT", None)

    def run(command):
        guard()
        return subprocess.run([sys.executable, "-I", "-B", MODELS, command, "--host", host], cwd=project,
                              env=env, capture_output=True, text=True, errors="replace")

    checked = run("check")
    if checked.returncode == 1:
        synced = run("sync")
        if synced.returncode:
            raise ValueError("Agent adapter sync failed: " + (synced.stderr or synced.stdout).strip())
        checked = run("check")
    if checked.returncode:
        raise ValueError("Agent adapter check failed: " + (checked.stderr or checked.stdout).strip())


def advance(project_root, contract_path, repo, host, executable, *, verify_models=False):
    """Advance a current pre-review state once; return running, reviewed or blocked.

    An immutable phase ID derives from the exact previous state. Re-entry recovers
    the recorded dispatch and result rather than starting another review. Failed
    operations and undecodable responses may receive bounded technical retries.
    """
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Review step requires absolute project and contract paths")
    value = workflow.contract(str(contract))
    if repo not in value["repos"]:
        raise ValueError("Unknown reviewer repository")
    operations = contract.parent / "operations"
    phase.agent_operation.runtime_access.guard(contract, [project, project / HELPER, operations,
                                                             operations / "review-step.lock"])
    with workflow.state.open_directory(operations, create=True) as directory:
        fd = journal.descriptor_paths.open_shared_file("review-step.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                       0o600, dir_fd=directory)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return _advance(project, contract, value, repo, host, executable, verify_models)
        finally:
            os.close(fd)


def technical_failure(observation, end, *, contract):
    """Classify only observed process/format failures; retain real blockers."""
    phase.agent_operation.runtime_access.guard(contract, [Path(__file__).with_name("agent_review_retry.py")])
    return load("agent_review_retry").technical_failure(observation, end, decode=review.response.decode)


def blocked_result(operations, identifier, end):
    """Expose the reviewer's actual blocker while retaining the full observation."""
    observation = phase.agent_operation.inspect(operations, identifier, recorded_end=end)
    reason = (phase.agent_operation.reported_blocker_reason(observation)
              or "Reviewer did not complete; inspect the recorded phase evidence")
    return {"status": "blocked", "phase_id": identifier, "phase_status": end.get("status"),
            "reason": reason, "observation": observation}


def select_attempt(project, contract, value, repo, state_hash, previous):
    """Reconcile completed attempts against their recorded phases before retrying."""
    limit = value.get("autonomy", {}).get("technical_retries", 0)
    recovery_limit = value.get("autonomy", {}).get("recovery_retries", 0)
    base = "auto-review-" + state_hash
    operations = contract.parent / "operations"
    for number in range(limit + recovery_limit + 1):
        identifier = base if number == 0 else base + "-retry-" + str(number)
        end_path = contract.parent / "telemetry" / (identifier + "-end.json")
        marker, *_ = preintent_retry.paths(contract, identifier)
        phase.agent_operation.runtime_access.guard(contract, [end_path, marker])
        if phase.artifact_exists(marker):
            try:
                preintent_retry.validate(contract, value, repo, identifier, state_hash, workflow=workflow,
                                         journal=journal, agent=phase.agent_operation)
            except BlockingIOError:
                return identifier, number, {"status": "running", "phase_id": identifier}
            if number >= limit:
                if recovery_limit:
                    phase.agent_operation.runtime_access.guard(contract, [Path(__file__).with_name("author_recovery_proof.py")])
                recovered = load("author_recovery_proof").successful(contract, value, repo, state_hash, identifier,
                    live=False, guard_path=workflow.guard_path) if recovery_limit else None
                if recovered is None:
                    return identifier, number, {"status": "blocked", "phase_id": identifier,
                        "reason": "Review technical retries exhausted", "failure": "pre-intent", "technical_retries_used": limit,
                        "technical_retries_limit": limit}
            scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
            workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
            continue
        if not phase.artifact_exists(end_path):
            return identifier, number, None
        end, _ = journal.read(end_path)
        outcome = end.get("status")
        if outcome not in {"passed", "failed", "blocked", "interrupted"}:
            raise ValueError("Invalid recorded review phase status")
        recorded = phase.finish(project, contract, identifier, status=outcome)
        if recorded.get("status") != "recorded":
            return identifier, number, {"status": "uncertain", "phase_id": identifier}
        observation = recorded["observation"]
        failure = technical_failure(observation, end, contract=contract)
        if failure is None:
            return identifier, number, None
        if number >= limit:
            return identifier, number, {"status": "blocked", "phase_id": identifier,
                                       "reason": "Review technical retries exhausted", "failure": failure,
                                       "technical_retries_used": limit, "technical_retries_limit": limit,
                                       "observation": observation}
        scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
        workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
    raise ValueError("Review retry selection failed")


def _advance(project, contract, value, repo, host, executable, verify_models=False):
    events = workflow.history(contract.parent / repo, value)
    if not events or events[-1][2].get("status") != "pre-review-passed":
        raise ValueError("Review step requires a current pre-review-passed state")
    previous_path, previous = events[-1][1:]
    state_hash = workflow.guarded_sha(previous_path, value)
    identifier, retry_number, stopped = select_attempt(project, contract, value, repo, state_hash, previous)
    if stopped is not None:
        if stopped.get("status") == "blocked" and stopped.get("failure") == "pre-intent":
            try:
                phase.agent_operation.runtime_access.guard(contract, [Path(__file__).with_name("author_host_diagnostic.py")])
                diagnostic = load("author_host_diagnostic").observe(contract, value, repo, previous_path, identifier,
                    workflow=workflow, journal=journal, runtime=phase.agent_operation.runtime_access,
                    agent=phase.agent_operation, preintent=preintent_retry, readonly=True)
            except (OSError, ValueError) as error:
                return {**stopped, "diagnostic": {"status": "unverified", "reason": str(error)}}
            if diagnostic is not None:
                if (value.get("autonomy") or {}).get("recovery_retries", 0) > 0:
                    phase.agent_operation.runtime_access.guard(contract, [Path(__file__).with_name("recovery_probe.py")])
                    probe = load("recovery_probe")
                    check_id = probe.host_adapter(identifier, contract=contract,
                                                  runtime=phase.agent_operation.runtime_access).CHECK_ID
                    observation_id = probe.identifier(state_hash, identifier, check_id, "before", "")
                    task_path = contract.parent / "operations" / (observation_id + "-recovery-probe-task.json")
                    phase.agent_operation.runtime_access.guard(contract, [task_path])
                    if diagnostic["condition"] != "available" or workflow.guarded_exists(task_path, value):
                        try:
                            observation = probe.observe(str(contract), repo, previous_path, identifier, check_id, "before")
                        except (OSError, ValueError) as error:
                            return {**stopped, "diagnostic": diagnostic,
                                    "dependency_observation": {"status": "unverified", "reason": str(error)}}
                        if observation["status"] in {"running", "uncertain"}:
                            return {**stopped, "status": observation["status"], "diagnostic": diagnostic,
                                    **({"reconciliation_required": True, "reason": observation.get("reason")}
                                       if observation.get("reconciliation_required") is True else {}),
                                    "dependency_observation": observation}
                        if observation["status"] == "unavailable":
                            return {**stopped, "diagnostic": diagnostic, "dependency_observation": observation,
                                    "blocker": observation_id}
                        return {**stopped, "diagnostic": diagnostic, "dependency_observation": observation}
                return {**stopped, "diagnostic": diagnostic}
        return stopped
    operations = contract.parent / "operations"
    declaration = operations / (identifier + "-dispatch.json")
    task_path = operations / (identifier + "-task.json")
    end_path = contract.parent / "telemetry" / (identifier + "-end.json")
    phase.agent_operation.runtime_access.guard(contract, [declaration, task_path, end_path])
    if not phase.artifact_exists(declaration):
        for field in ("scope_path", "baseline_dir", "source_manifest", "matrix_path"):
            if not previous.get(field):
                raise ValueError("Review step is missing " + field)
        args = ["validate-submission", "--contract", contract, "--repo", repo, "--matrix", previous["matrix_path"],
                "--manifest", previous["source_manifest"]]
        if previous.get("deliverable_manifest_path"):
            args += ["--deliverable-manifest", previous["deliverable_manifest_path"]]
        helper(project, *args)
        packet = contract.parent / ("review-packet-" + identifier + "-" + secrets.token_hex(8))
        phase.agent_operation.runtime_access.guard(contract, [packet])
        helper(project, "packet", "--contract", contract, "--repo", repo, "--scope", previous["scope_path"],
               "--baseline", previous["baseline_dir"], "--out", packet)
        prompt = prompt_for(project, contract, value, repo, previous, packet, events, identifier)
    else:
        declared, _ = journal.read(declaration)
        prompt = declared.get("prompt")
        # start() adds this prefix itself; strip only the exact current binding.
        prefix = review.response.bound_prompt_prefix(value, repo, None, previous_path, previous)
        if not isinstance(prompt, str) or not prompt.startswith(prefix):
            raise ValueError("Recorded reviewer dispatch does not bind the current state")
        prompt = prompt[len(prefix):]
    if not phase.artifact_exists(end_path):
        if not phase.artifact_exists(task_path):
            if verify_models:
                ensure_models(project, contract, host)
            try:
                phase.start(project, contract, identifier, "review", repo, host, executable, prompt)
            except ValueError:
                marker, *_ = preintent_retry.paths(contract, identifier)
                if phase.artifact_exists(marker):
                    return {"status": "running", "phase_id": identifier}
                raise
            return {"status": "running", "phase_id": identifier}
        observation = phase.agent_operation.inspect(operations, identifier)
        if observation["status"] == "absent":
            diagnostic = operations / (identifier + "-worker-stderr")
            phase.agent_operation.runtime_access.guard(contract, [diagnostic])
            if phase.artifact_exists(diagnostic):
                with journal.open_regular(diagnostic) as handle:
                    error = handle.read().decode("utf-8", errors="replace")
                if error:
                    preintent_retry.record(contract, value, repo, identifier, state_hash,
                                           workflow=workflow, journal=journal, agent=phase.agent_operation)
                    return {"status": "running", "phase_id": identifier}
            if verify_models:
                ensure_models(project, contract, host)
            try:
                phase.start(project, contract, identifier, "review", repo, host, executable, prompt)
            except ValueError:
                marker, *_ = preintent_retry.paths(contract, identifier)
                if phase.artifact_exists(marker):
                    return {"status": "running", "phase_id": identifier}
                raise
            return {"status": "running", "phase_id": identifier}
        if observation["status"] in {"running", "uncertain"}:
            return {"status": ("blocked" if observation.get("binding_status") == "unverified"
                               and observation["status"] == "uncertain" else observation["status"]),
                    "phase_id": identifier,
                    **({"reason": observation["binding_reason"], "observation": observation}
                       if observation.get("binding_status") == "unverified" else {})}
        try:
            phase.agent_operation.require_phase_status(observation, "passed")
            outcome = "passed"
        except ValueError:
            outcome = "blocked" if observation["status"] in {"result", "recovered-result", "incomplete-result"} else "failed"
        result = phase.finish(project, contract, identifier, status=outcome)
        if result["status"] != "recorded":
            return {"status": result["status"], "phase_id": identifier}
        if technical_failure(result["observation"], result["phase"], contract=contract):
            return _advance(project, contract, value, repo, host, executable, verify_models)
    end, _ = journal.read(end_path)
    if end.get("status") != "passed":
        return blocked_result(operations, identifier, end)
    result = review.materialize(project, contract, identifier)
    request_path = contract.parent / "reviews" / repo / identifier / "transition-request.json"
    request = {"status": result["status"], "source_manifest": previous["source_manifest"],
               "review_path": result["review_path"]}
    review.publish_once(request_path, request)
    out = contract.parent / repo / ("state-" + str(len(events) + 1) + ".json")
    helper(project, "transition", "--contract", contract, "--repo", repo, "--file", request_path, "--out", out)
    return {"status": result["status"], "phase_id": identifier, "technical_retries_used": retry_number,
            "state_path": str(out),
            "review_path": result["review_path"]}
