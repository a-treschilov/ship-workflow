"""Run independently proposed amendment checks as resumable, locked operations."""

import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import threading


def load(name):
    spec = importlib.util.spec_from_file_location("ship_amendment_execution_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


probe = load("autonomous_amendment_probe")
protection = load("autonomous_check_protection")
retry = load("amendment_check_retry")
workflow, journal, runtime = probe.workflow, probe.journal, probe.runtime
RUNNER = ".agents/workflows/ship-fix/scripts/ship_run_checks.py"


def parameters(contract, repo, state_hash, entry, attempt=0, checkpoint=None):
    if type(attempt) is not int or attempt < 0:
        raise ValueError("Invalid requirement check attempt")
    criterion_hash = hashlib.sha256(entry["criterion_id"].encode()).hexdigest()
    identifier = "auto-amendment-check-" + state_hash + "-" + criterion_hash
    if attempt:
        identifier += "-retry-" + str(attempt)
    directory = contract.parent / "amendment-checks" / repo / identifier
    binding = ("-" + hashlib.sha256(json.dumps(checkpoint, ensure_ascii=True, sort_keys=True,
                        separators=(",", ":")).encode()).hexdigest()) if checkpoint is not None else ""
    argv_file = directory.parent / (identifier + binding + "-argv.json")
    argv = [sys.executable, "-I", "-B", RUNNER, "amendment-evidence", "--contract", str(contract),
            "--repo", repo, "--criterion", entry["criterion_id"], "--phase-id", identifier,
            "--argv-json", str(argv_file), "--out-dir", str(directory)]
    return identifier, directory, argv_file, argv


def select_attempt(project, contract, value, repo, previous, state_hash, entry, locks):
    """Retain interrupted attempts and retry only after observing their termination."""
    limit = value.get("autonomy", {}).get("technical_retries", 0)
    operations = contract.parent / "operations"
    for attempt in range(limit + 1):
        identifier, directory, _, _ = parameters(contract, repo, state_hash, entry, attempt)
        task_path = operations / (identifier + "-amendment-task.json")
        runtime.guard(contract, [task_path])
        task = None
        if probe.phase.artifact_exists(task_path):
            task, _ = journal.read(task_path)
            if not isinstance(task, dict) or not isinstance(task.get("protection"), dict):
                raise ValueError("Requirement check task lacks source protection")
        _, _, argv_file, argv = parameters(contract, repo, state_hash, entry, attempt,
                                           task["protection"] if task else None)
        runtime.guard(contract, [operations, directory, argv_file])
        observation = journal.inspect_current(operations, identifier)
        if observation.get("binding_status") == "unverified":
            return attempt, {"status": "running" if observation["status"] == "running" else "blocked",
                             "phase_id": identifier, "reason": observation["binding_reason"],
                             "observation": observation}
        status = observation.get("status")
        if status == "running":
            return attempt, None
        if status == "absent":
            marker, diagnostic, _, _ = retry.paths(contract, identifier)
            runtime.guard(contract, [marker, diagnostic])
            if probe.phase.artifact_exists(marker):
                try:
                    retry.validate(contract, value, identifier, state_hash, workflow=workflow, journal=journal)
                except BlockingIOError:
                    return attempt, {"status": "running", "phase_id": identifier}
                try:
                    protection.verify(contract, value, repo, identifier, task["protection"],
                                      workflow=workflow, journal=journal)
                except ValueError as error:
                    return attempt, {"status": "blocked", "phase_id": identifier,
                        "reason": "Requirement check source protection failed: " + str(error),
                        "protection": task["protection"].get("baselines")}
            elif probe.phase.artifact_exists(diagnostic):
                with journal.open_regular(diagnostic) as handle:
                    failed = bool(handle.read())
                if not failed:
                    return attempt, None
                if (task is None or task.get("id") != identifier or task.get("repo") != repo
                        or task.get("state_sha256") != state_hash or task.get("attempt") != attempt
                        or task.get("criterion_id") != entry["criterion_id"] or task.get("argv") != argv
                        or task.get("cwd") != str(project) or task.get("locks") != locks):
                    raise ValueError("Requirement check retry differs from its declared task")
                try:
                    protection.verify(contract, value, repo, identifier, task["protection"],
                                      workflow=workflow, journal=journal)
                except ValueError as error:
                    return attempt, {"status": "blocked", "phase_id": identifier,
                        "reason": "Requirement check source protection failed: " + str(error),
                        "protection": task["protection"].get("baselines")}
                if not retry.record(contract, value, identifier, state_hash, workflow=workflow, journal=journal):
                    return attempt, None
                try:
                    retry.validate(contract, value, identifier, state_hash, workflow=workflow, journal=journal)
                except BlockingIOError:
                    return attempt, {"status": "running", "phase_id": identifier}
            else:
                return attempt, None
            if attempt == limit:
                return attempt, {"status": "blocked", "phase_id": identifier,
                    "reason": "Requirement check technical retries exhausted", "criterion_id": entry["criterion_id"],
                    "technical_retries_used": attempt, "technical_retries_limit": limit}
            scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
            workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
            continue
        if task is None:
            raise ValueError("Observed requirement check has no sealed task")
        intent = observation.get("intent", {})
        if (intent.get("argv") != argv or intent.get("cwd") != str(project) or intent.get("stdin_sha256") is not None
                or intent.get("locks") != locks or intent.get("policy_contract") != str(contract)):
            raise ValueError("Requirement check attempt differs from its declared task")
        if status == "uncertain":
            process = observation.get("process", {})
            if process.get("status") != "exited":
                return attempt, None
            for suffix, key in (("-stdout", "stdout_sha256"), ("-stderr", "stderr_sha256")):
                if journal.file_sha256(operations / (identifier + suffix)) != process.get(key):
                    raise ValueError("Interrupted requirement check output changed")
            try:
                protection.verify(contract, value, repo, identifier, task.get("protection"),
                                  workflow=workflow, journal=journal)
            except ValueError as error:
                return attempt, {"status": "blocked", "phase_id": identifier,
                    "reason": "Requirement check source protection failed: " + str(error),
                    "protection": task.get("protection", {}).get("baselines")}
        elif status == "finished":
            try:
                protection.verify(contract, value, repo, identifier, task.get("protection"),
                                  workflow=workflow, journal=journal)
            except ValueError as error:
                return attempt, {"status": "blocked", "phase_id": identifier,
                    "reason": "Requirement check source protection failed: " + str(error),
                    "protection": task.get("protection", {}).get("baselines")}
            if (observation.get("result", {}).get("exit_code") in {0, 1}
                    and probe.phase.artifact_exists(directory / "evidence-input.json")):
                return attempt, None
        else:
            raise ValueError("Invalid requirement check observation")
        if attempt == limit:
            return attempt, {"status": "blocked", "phase_id": identifier,
                "reason": "Requirement check technical retries exhausted", "criterion_id": entry["criterion_id"],
                "technical_retries_used": attempt, "technical_retries_limit": limit}
        scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
        workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
    raise ValueError("Requirement check retry selection failed")


def preflight(contract_path, identifier, argv, cwd, stdin, locks):
    """Revalidate source, agent proposal, argv and locks after acquiring locks."""
    contract = Path(contract_path)
    task_path = contract.parent / "operations" / (identifier + "-amendment-task.json")
    runtime.guard(contract, [task_path, Path(cwd), Path(cwd) / RUNNER])
    task, _ = journal.read(task_path)
    required_keys = {"schema_version", "id", "contract_path", "contract_sha256", "state_path", "state_sha256",
                     "repo", "host", "executable", "criterion_id", "attempt", "protection", "cwd", "argv", "locks"}
    if (not isinstance(task, dict) or set(task) != required_keys or task["schema_version"] != 1
            or task["id"] != identifier or task["contract_path"] != str(contract)
            or task["cwd"] != cwd or task["argv"] != argv or task["locks"] != locks or stdin is not None):
        raise ValueError("Requirement check task differs from the locked operation")
    value = workflow.contract(str(contract))
    if workflow.guarded_sha(contract, value) != task["contract_sha256"] or task["repo"] not in value["repos"]:
        raise ValueError("Requirement check contract changed")
    events = workflow.history(contract.parent / task["repo"], value)
    if (not events or str(events[-1][1]) != task["state_path"] or events[-1][2].get("status") != "gates-passed"
            or workflow.guarded_sha(events[-1][1], value) != task["state_sha256"]):
        raise ValueError("Requirement check predecessor changed")
    previous = events[-1][2]
    scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
    workflow.fresh(value, task["repo"], previous["source_manifest"], scope, previous.get("excludes", []))
    protection.verify(contract, value, task["repo"], identifier, task["protection"], workflow=workflow,
                      journal=journal, require_complete=True)
    expected_locks = workflow.repo_handoffs.consumer_locks(value, task["repo"], workflow=workflow, journal=journal)
    if locks != expected_locks:
        raise ValueError("Requirement check locks changed")
    proposal = probe.advance(cwd, str(contract), task["repo"], task["host"], task["executable"],
                             verify_models=False, observe_only=True)
    entries = [item for item in proposal.get("checks", []) if item["criterion_id"] == task["criterion_id"]]
    if proposal.get("status") != "ready" or len(entries) != 1:
        raise ValueError("Requirement check lacks a completed agent proposal")
    attempt, stopped = select_attempt(Path(cwd), contract, value, task["repo"], previous, task["state_sha256"],
                                      entries[0], locks)
    if stopped is not None or task["attempt"] != attempt:
        raise ValueError("Requirement check retry does not match observed attempts")
    expected_id, directory, argv_file, expected_argv = parameters(contract, task["repo"], task["state_sha256"], entries[0],
                                                                   attempt, task["protection"])
    runtime.guard(contract, [directory, argv_file, Path(sys.executable)])
    recorded, _ = journal.read(argv_file)
    if identifier != expected_id or argv != expected_argv or recorded != entries[0]["argv"]:
        raise ValueError("Requirement check differs from the agent proposal")


def advance(project_root, contract_path, repo, host, executable, *, verify_models=True):
    """Advance one check at a time and publish actual results for the checker."""
    project, contract = Path(project_root), Path(contract_path)
    proposal = probe.advance(project, contract, repo, host, executable, verify_models=verify_models)
    if proposal.get("status") != "ready" or not proposal.get("checks"):
        return proposal
    value = workflow.contract(str(contract))
    events = workflow.history(contract.parent / repo, value)
    state_path = events[-1][1]
    state_hash = workflow.guarded_sha(state_path, value)
    operations = contract.parent / "operations"
    evidence, bound_operations = {}, {}
    for entry in proposal["checks"]:
        locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
        runtime.guard(contract, [Path(item["path"]) for item in locks])
        attempt, stopped = select_attempt(project, contract, value, repo, events[-1][2], state_hash, entry, locks)
        if stopped is not None:
            return stopped
        identifier, directory, _, _ = parameters(contract, repo, state_hash, entry, attempt)
        task_path = operations / (identifier + "-amendment-task.json")
        output = directory / "evidence.json"
        runtime.guard(contract, [operations, task_path, directory, output])
        if probe.phase.artifact_exists(task_path):
            saved, _ = journal.read(task_path)
            checkpoint = saved.get("protection")
        else:
            checkpoint = protection.prepare(contract, value, repo, identifier, events[-1][2],
                                            workflow=workflow, journal=journal)
        _, _, argv_file, argv = parameters(contract, repo, state_hash, entry, attempt, checkpoint)
        runtime.guard(contract, [argv_file])
        with workflow.state.open_directory(argv_file.parent, create=True):
            pass
        probe.review.review.publish_once(argv_file, entry["argv"])
        task = {"schema_version": 1, "id": identifier, "contract_path": str(contract),
                "contract_sha256": workflow.guarded_sha(contract, value), "state_path": str(state_path),
                "state_sha256": state_hash, "repo": repo, "host": host, "executable": executable,
                "criterion_id": entry["criterion_id"], "attempt": attempt, "protection": checkpoint,
                "cwd": str(project), "argv": argv, "locks": locks}
        probe.review.review.publish_once(task_path, task)
        observation = journal.inspect_current(operations, identifier)
        if observation["status"] == "absent":
            try:
                worker = journal.start_worker(operations, identifier, argv, project, locks=locks, policy_contract=str(contract))
            except ValueError:
                marker, _, _, _ = retry.paths(contract, identifier)
                if probe.phase.artifact_exists(marker):
                    return {"status": "running", "phase_id": identifier}
                raise
            if worker is not None:
                threading.Thread(target=worker.wait, daemon=True).start()
            return {"status": "running", "phase_id": identifier, "worker_pid": worker.pid if worker else None}
        if observation["status"] in {"running", "uncertain"}:
            return {"status": ("blocked" if observation.get("binding_status") == "unverified"
                               and observation["status"] == "uncertain" else observation["status"]),
                    "phase_id": identifier,
                    **({"reason": observation["binding_reason"], "observation": observation}
                       if observation.get("binding_status") == "unverified" else {})}
        intent = observation.get("intent", {})
        if (intent.get("argv") != argv or intent.get("cwd") != str(project) or intent.get("stdin_sha256") is not None
                or intent.get("locks") != locks or intent.get("policy_contract") != str(contract)):
            raise ValueError("Requirement check operation differs from its declared task")
        exit_code = observation.get("result", {}).get("exit_code")
        if (observation.get("status") != "finished" or exit_code not in {0, 1}
                or not probe.phase.artifact_exists(directory / "evidence-input.json")):
            return {"status": "blocked", "phase_id": identifier, "reason": "Requirement check did not produce evidence",
                    "criterion_id": entry["criterion_id"], "output_dir": str(directory)}
        try:
            protection.verify(contract, value, repo, identifier, checkpoint, workflow=workflow, journal=journal)
        except ValueError as error:
            return {"status": "blocked", "phase_id": identifier,
                    "reason": "Requirement check source protection failed: " + str(error),
                    "protection": checkpoint.get("baselines")}
        if not probe.phase.artifact_exists(output):
            probe.review.review.record_evidence(project, contract, repo, directory / "evidence-input.json", output)
        evidence[entry["criterion_id"]] = str(output)
        if intent.get("binding_handoff_required") is True:
            bound_operations[entry["criterion_id"]] = identifier
    selection = load("autonomous_amendment_evidence")
    selection_path = selection.publish(contract, value, repo, state_path, evidence, workflow=workflow, journal=journal,
                                       operations=bound_operations)
    return {"status": "ready", "selection_path": selection_path, "evidence": evidence}
