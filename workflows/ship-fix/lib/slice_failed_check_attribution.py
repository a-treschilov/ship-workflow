"""Independently attribute a failed whole-repository check to accepted slice source."""

import importlib.util
import hashlib
import json
import os
from pathlib import Path
import re
from datetime import datetime, timezone
from contextlib import contextmanager, ExitStack, nullcontext
import fcntl
import stat


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_failed_check_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gates = load("autonomous_gates")
review = gates.review
phase, workflow, journal, runtime = review.phase, gates.workflow, gates.journal, gates.runtime


class UnconfirmedFailedCheck(ValueError):
    def __init__(self, operation, observation, reason="Failed check operation requires a confirmed result before attribution"):
        super().__init__(reason)
        self.operation, self.observation = operation, observation


def confirmed_failed_check(contract, operation_id, *, expected_sha256=None):
    operations = contract.parent / "operations"
    journal.validate_identifier(operation_id)
    suffixes = (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json",
                "-stdout", "-stderr", "-worker-request.json", "-worker-binding.json",
                "-handoff-complete.json", "-handoff-failure.json")
    runtime.guard(contract, [operations, *(operations / (operation_id + suffix) for suffix in suffixes)])
    try:
        observed = journal.inspect_current(operations, operation_id)
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise UnconfirmedFailedCheck(operation_id, {"status": "unavailable", "reason": str(error)},
                                     "Failed check operation cannot be verified before attribution") from error
    if not isinstance(observed, dict) or observed.get("status") != "finished" or observed.get("binding_status") == "unverified":
        raise UnconfirmedFailedCheck(operation_id, observed)
    outcome = observed.get("result")
    if not isinstance(outcome, dict) or type(outcome.get("exit_code")) is not int or outcome["exit_code"] != 1:
        raise UnconfirmedFailedCheck(operation_id, observed, "Failed check operation result does not confirm the failure")
    try:
        recorded, digest = journal.read(operations / (operation_id + "-result.json"))
    except (OSError, ValueError, TypeError) as error:
        raise UnconfirmedFailedCheck(operation_id, observed, "Failed check result changed during attribution") from error
    if recorded != outcome or (expected_sha256 is not None and digest != expected_sha256):
        raise UnconfirmedFailedCheck(operation_id, observed, "Failed check result changed during attribution")
    return observed, digest


def possibly_live(observation):
    if not isinstance(observation, dict):
        return True
    # An observation of a different or unverified worker cannot establish that
    # the originally dispatched worker has exited, even if it contains a
    # terminal result. Likewise, an inaccessible or missing journal does not
    # prove that the process which owned it has stopped.
    status = observation.get("status")
    if observation.get("binding_status") == "unverified" or not isinstance(status, str) or status not in {
            "running", "uncertain", "finished"}:
        return True
    process = observation.get("process")
    process_status = process.get("status") if isinstance(process, dict) else None
    if observation.get("status") == "running" or (isinstance(process, dict) and process_status != "exited"):
        return True
    nested = observation.get("observation")
    if isinstance(nested, dict):
        if possibly_live(nested):
            return True
        nested_process = nested.get("process")
        if nested.get("status") == "finished" or (isinstance(nested_process, dict) and nested_process.get("status") == "exited"):
            return False
    return observation.get("status") in {"running", "uncertain"} and process_status != "exited"


def unconfirmed_status(error):
    observation = error.observation if isinstance(error.observation, dict) else {"status": "unavailable"}
    live = possibly_live(observation)
    if live:
        observation = {**observation, "possibly_live": True}
    return {"status": "uncertain" if live else "blocked", "stage": "slice-check-attribution",
            "phase_id": error.operation, "reason": str(error), "observation": observation,
            "reconciliation_required": True, "next_action": "observe" if live else "inspect-evidence"}


def inspect_attribution(contract, operations, identifier):
    names = (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout",
             "-stderr", "-worker-request.json", "-worker-binding.json", "-handoff-complete.json", "-handoff-failure.json")
    runtime.guard(contract, [operations, *(operations / (identifier + suffix) for suffix in names)])
    return journal.inspect_current(operations, identifier)


def require_current_attribution(contract, identifier):
    observed = inspect_attribution(contract, contract.parent / "operations", identifier)
    process = observed.get("process") if isinstance(observed, dict) else None
    if (not isinstance(observed, dict) or observed.get("binding_status") == "unverified"
            or not (observed.get("status") == "finished" or
                    (observed.get("status") == "uncertain" and isinstance(process, dict)
                     and process.get("status") == "exited"))):
        raise ValueError("Original attribution worker binding or terminal result cannot be verified")
    return observed


@contextmanager
def observation_publication_boundary(contract, value, deadline):
    """Serialize an observation with gate selection, recovery and run history writers."""
    operations = contract.parent / "operations"
    gate_path = operations / "gates-step.lock"
    recovery_path = operations / "same-run-recovery.lock"
    anchor_path = operations / "same-run-recovery.lock-anchor"
    recovery_enabled = (value.get("autonomy") or {}).get("recovery_retries", 0) > 0
    paths = [contract.parent, operations, gate_path]
    if recovery_enabled:
        paths.extend((recovery_path, anchor_path))
    runtime.guard(contract, paths)
    with ExitStack() as stack:
        directory = stack.enter_context(workflow.state.open_directory(operations))
        gate = os.open(gate_path.name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        stack.callback(os.close, gate)
        fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
        recovery = None
        if recovery_enabled:
            recovery = os.open(recovery_path.name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            stack.callback(os.close, recovery)
            fcntl.flock(recovery, fcntl.LOCK_SH | fcntl.LOCK_NB)
        root = stack.enter_context(workflow.state.open_directory(contract.parent))
        fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def verify():
            runtime.guard(contract, paths)
            if deadline is not None and datetime.now(timezone.utc) >= deadline:
                raise ValueError("Autonomous deadline reached while serializing attribution publication")
            root_named = os.stat(contract.parent, follow_symlinks=False)
            operations_named = os.stat(operations.name, dir_fd=root, follow_symlinks=False)
            gate_info = os.fstat(gate)
            gate_named = os.stat(gate_path.name, dir_fd=directory, follow_symlinks=False)
            if (not os.path.samestat(root_named, os.fstat(root))
                    or not os.path.samestat(operations_named, os.fstat(directory))
                    or not stat.S_ISREG(gate_info.st_mode) or gate_info.st_uid != os.getuid()
                    or stat.S_IMODE(gate_info.st_mode) & 0o077 or not os.path.samestat(gate_info, gate_named)):
                raise ValueError("Attribution serialization lock changed")
            if recovery is not None:
                info = os.fstat(recovery)
                named = os.stat(recovery_path.name, dir_fd=directory, follow_symlinks=False)
                anchor = os.stat(anchor_path.name, dir_fd=directory, follow_symlinks=False)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or stat.S_IMODE(info.st_mode) & 0o077 or not os.path.samestat(info, named)
                        or not os.path.samestat(info, anchor)):
                    raise ValueError("Recovery serialization lock changed")

        verify()
        yield verify


@contextmanager
def observation_stop_boundary(contract):
    """Order observation publication with an active supervisor's stop request."""
    operations = contract.parent / "operations"
    request_path, stop_path = operations / "supervisor-request.lock", operations / "supervisor-stop.json"
    controller_paths = [operations / "supervisor-config.json", operations / "supervisor.lock",
                        operations / "supervisor-guard.lock", operations / "supervisor-status.json"]
    runtime.guard(contract, [request_path, stop_path, *controller_paths])
    with ExitStack() as stack:
        directory = stack.enter_context(workflow.state.open_directory(operations))
        if (not journal.exists_at(directory, request_path.name)
                and any(journal.exists_at(directory, path.name) for path in controller_paths)):
            raise ValueError("Supervisor request lock is missing")
        if journal.exists_at(directory, request_path.name):
            request = os.open(request_path.name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        else:
            request = journal.descriptor_paths.open_shared_file(
                request_path.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        stack.callback(os.close, request)
        info = os.fstat(request)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise ValueError("Invalid supervisor request lock")
        fcntl.flock(request, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.path.samestat(info, os.stat(request_path.name, dir_fd=directory, follow_symlinks=False)):
            raise ValueError("Supervisor request lock changed")
        if journal.exists_at(directory, stop_path.name):
            raise ValueError("Supervisor stop requested before attribution publication")
        yield


def inspect_failed_phase(project, contract, value, repo, kind, identifier, previous_path, previous):
    """Reconstruct one failed check from its existing evidence without dispatching work."""
    if kind not in {"pre-review", "gates"} or not isinstance(identifier, str):
        raise ValueError("Invalid failed check selection")
    state_hash = workflow.guarded_sha(previous_path, value)
    base = "auto-" + kind + "-" + state_hash
    match = re.fullmatch(re.escape(base) + r"(?:-retry-([1-9][0-9]*))?", identifier)
    if not match:
        raise ValueError("Failed check does not bind the current repository state")
    attempt = int(match.group(1) or 0)
    selected = (gates.pre_review_attempt(contract, value, repo, state_hash) if kind == "pre-review"
                else gates.gate_attempt(contract, value, repo, state_hash))
    if attempt != selected:
        raise ValueError("Failed check is not the selected current attempt")
    operations = contract.parent / "operations"
    task_path = operations / (identifier + "-gate-task.json")
    output = operations / (identifier + "-stdout")
    start_path = contract.parent / "telemetry" / (identifier + "-start.json")
    end_path = contract.parent / "telemetry" / (identifier + "-end.json")
    runtime.guard(contract, [task_path, output, start_path, end_path])
    observed, _ = confirmed_failed_check(contract, identifier)
    task = workflow.guarded_load(task_path, value)
    if not isinstance(task, dict) or task.get("cwd") != str(project):
        raise ValueError("Failed check task has the wrong project")
    gates.preflight(str(contract), identifier, task.get("argv"), task["cwd"], None, task.get("locks"))
    intent = observed.get("intent")
    if (not isinstance(intent, dict) or intent.get("argv") != task.get("argv")
            or intent.get("cwd") != task["cwd"] or intent.get("locks") != task.get("locks")
            or intent.get("stdin_sha256") is not None or intent.get("policy_contract") != str(contract)):
        raise ValueError("Failed check operation differs from its declared task")
    start, start_sha = journal.read(start_path)
    end, _ = journal.read(end_path)
    identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                "phase_id": identifier, "phase": kind}
    if (not isinstance(start, dict) or not isinstance(end, dict) or start.get("event") != "phase-start"
            or end.get("event") != "phase-end" or end.get("start_sha256") != start_sha
            or end.get("status") != "failed"
            or any(start.get(key) != expected or end.get(key) != expected for key, expected in identity.items())
            or workflow.timestamp(start["at"]) < workflow.timestamp(previous["at"])
            or workflow.timestamp(end["at"]) < workflow.timestamp(start["at"])):
        raise ValueError("Failed check phase does not bind the current repository state")
    group = "pre_review_checks" if kind == "pre-review" else "required_gates"
    declared = {item["id"] for item in value[group][repo]}
    evidence, failures = {}, []
    out_dir = contract.parent / kind / repo / identifier
    if kind == "pre-review":
        with journal.open_regular(output) as handle:
            raw = handle.read()
        if hashlib.sha256(raw).hexdigest() != observed["result"].get("stdout_sha256"):
            raise ValueError("Failed check output changed during observation")
        summary = json.loads(raw)
        repos = summary.get("repos") if isinstance(summary, dict) else None
        entry = repos.get(repo) if isinstance(repos, dict) else None
        checks = entry.get("checks") if isinstance(entry, dict) else None
        if (not isinstance(summary, dict) or summary.get("command") != "checks"
                or summary.get("status") != "failed" or summary.get("exit_code") != 1
                or not isinstance(repos, dict) or set(repos) != {repo}
                or not isinstance(entry, dict) or entry.get("group") != group
                or not isinstance(checks, dict) or set(checks) != declared):
            raise ValueError("Failed pre-review summary does not match the declared checks")
        for check_id, item in checks.items():
            if not isinstance(item, dict):
                raise ValueError("Invalid pre-review check observation")
            reference = item.get("evidence")
            if isinstance(reference, dict):
                path = workflow.check_paths.artifact(out_dir, check_id, "-record.json")
                runtime.guard(contract, [path])
                if reference.get("path") != str(path) or workflow.guarded_sha(path, value) != reference.get("sha256"):
                    raise ValueError("Pre-review evidence changed after check execution")
                evidence[check_id] = str(path)
            if item.get("status") == "failed":
                path = evidence.get(check_id)
                if item.get("selected") is not True or type(item.get("exit_code")) is not int or item["exit_code"] == 0 or not path:
                    raise ValueError("Failed pre-review check lacks bound evidence")
                record = workflow.guarded_load(path, value)
                if record.get("exit_code") != item["exit_code"]:
                    raise ValueError("Pre-review check exit code differs from its evidence")
                workflow.gate_failure_proof(value, repo, path, previous)
                failures.append({"id": check_id, "path": path, "sha256": workflow.guarded_sha(path, value)})
        return {"status": "blocked", "phase_id": identifier, "phase_status": "failed", "checks": checks,
                "evidence_paths": evidence, "repairable_failures": sorted(failures, key=lambda item: item["id"]),
                "observation": observed}
    checks = end.get("gate_results")
    if not isinstance(checks, dict) or set(checks) != declared:
        raise ValueError("Failed gate results do not match the declared checks")
    for check_id in declared:
        path = workflow.check_paths.artifact(out_dir, check_id, "-record.json")
        runtime.guard(contract, [path])
        if workflow.guarded_exists(path, value):
            evidence[check_id] = str(path)
    return {"status": "blocked", "phase_id": identifier, "phase_status": "failed", "gate_results": checks,
            "evidence_paths": evidence, "observation": observed}


def prepare(project, contract, value, repo, kind, *, failed_phase_id=None):
    """Reconstruct failed checks, accepted slice ownership and the frozen source."""
    if kind not in {"pre-review", "gates"} or repo not in value.get("slice_schedules", {}):
        raise ValueError("Failed-check attribution requires an integrated slice repository")
    events = workflow.history(contract.parent / repo, value)
    statuses = {"pre-review": {"implemented", "edited-unverified"}, "gates": {"reviewed", "reviewed-with-findings"}}
    if not events or events[-1][2].get("status") not in statuses[kind]:
        raise ValueError("Failed-check attribution has no current integrated source")
    workflow.validate_history(str(contract), repo)
    previous_path, previous = events[-1][1:]
    state_hash = workflow.guarded_sha(previous_path, value)
    gate_path = previous.get("slice_gate_path")
    if not isinstance(gate_path, str) or previous.get("artifact_hashes", {}).get(gate_path) != workflow.guarded_sha(gate_path, value):
        raise ValueError("Failed-check attribution lacks its sealed slice integration")
    gate = workflow.guarded_load(gate_path, value)
    schedule_path = value["slice_schedules"][repo]["path"]
    schedule, plan = workflow.checked_slice_schedule(value, repo, schedule_path)
    items = {item["id"]: item for item in schedule["slices"]}
    if not isinstance(gate, dict) or set(gate.get("slices", {})) != set(items):
        raise ValueError("Integrated slice gate differs from its schedule")
    names = workflow.source_names(value, repo)
    owners, slices = {}, {}
    for identifier, item in items.items():
        history = workflow.history(contract.parent / repo / "slices" / identifier, value)
        if not history or history[-1][2].get("status") != "accepted":
            raise ValueError("Failed-check attribution requires accepted slices")
        workflow.audit_slice_history(str(contract), repo, identifier, strict=True)
        path, event = history[-1][1:]
        digest = workflow.guarded_sha(path, value)
        if gate["slices"][identifier] != digest:
            raise ValueError("Accepted slice differs from the integrated gate")
        touched = event.get("touched")
        if (not isinstance(touched, list) or not all(workflow.in_scope(p, item["write_scope"], names) for p in touched)
                or not isinstance(event.get("author_agent_id"), str) or not event["author_agent_id"].strip()):
            raise ValueError("Accepted slice has invalid ownership evidence")
        slices[identifier] = {"path": str(path), "sha256": digest, "author_agent_id": event["author_agent_id"]}
        for key in names.keys(touched):
            owners.setdefault(key, []).append(identifier)
    result = (gates.advance(project, contract, repo, kind=kind) if failed_phase_id is None else
              inspect_failed_phase(project, contract, value, repo, kind, failed_phase_id, previous_path, previous))
    if result.get("status") != "blocked" or result.get("phase_status") != "failed":
        return None, result
    operation_id = result["phase_id"]
    operations = contract.parent / "operations"
    observed, failed_result_sha = confirmed_failed_check(contract, operation_id)
    checks = result.get("checks" if kind == "pre-review" else "gate_results")
    if not isinstance(checks, dict):
        raise ValueError("Failed check phase has no per-check observation")
    failures = sorted(key for key, entry in checks.items() if isinstance(entry, dict) and entry.get("status") == "failed")
    if not failures:
        return None, {**result, "reason": "Check phase has no attributable failure"}
    if kind == "pre-review" and [item.get("id") for item in result.get("repairable_failures", [])] != failures:
        return None, {**result, "reason": "Pre-review failures lack complete bound evidence"}
    group = "pre_review_checks" if kind == "pre-review" else "required_gates"
    declared = {item["id"]: item for item in value[group][repo]}
    evidence = result.get("evidence_paths")
    if not isinstance(evidence, dict) or not set(failures) <= set(declared):
        raise ValueError("Failed checks do not match their declarations")
    failure_logs, failure_paths, seals = {}, {}, []
    for check_id in failures:
        output = contract.parent / kind / repo / result["phase_id"]
        path = workflow.check_paths.artifact(output, check_id, "-record.json")
        log = workflow.check_paths.artifact(output, check_id, ".log")
        runtime.guard(contract, [path, log])
        if evidence.get(check_id) != str(path):
            raise ValueError("Failed check evidence path changed")
        proof = workflow.gate_failure_proof(value, repo, str(path), previous)
        record = workflow.guarded_load(path, value)
        execution = workflow.guarded_load(record["execution_record"], value)
        entry = checks[check_id]
        if (not isinstance(execution, dict) or execution.get("log") != str(log)
                or entry.get("selected") is not True or type(entry.get("exit_code")) is not int
                or entry["exit_code"] == 0 or record.get("exit_code") != entry["exit_code"]
                or str(log) not in record.get("artifact_hashes", {})):
            raise ValueError("Failed check does not bind its captured log")
        failure_logs[check_id], failure_paths[check_id] = str(log), str(path)
        seals.extend(proof)
    suffixes = ("-gate-task.json", "-intent.json", "-result.json", "-stdout", "-stderr")
    phase_paths = [operations / (operation_id + suffix) for suffix in suffixes]
    phase_paths.extend(contract.parent / "telemetry" / (operation_id + suffix) for suffix in ("-start.json", "-end.json"))
    runtime.guard(contract, phase_paths)
    seals.extend(str(path) for path in phase_paths)
    if kind == "pre-review" and value.get("deliverables", {}).get(repo):
        pointer = contract.parent / "deliverables" / repo / ("auto-" + state_hash) / "selection.json"
        runtime.guard(contract, [pointer])
        seals.append(str(pointer))
    retry_match = re.search(r"-retry-([1-9][0-9]*)$", operation_id)
    retry_binding = None
    if retry_match:
        retry_binding = gates.check_retry_binding(contract, value, repo, state_hash, kind, operation_id,
                                                  int(retry_match.group(1)))
        retry_proof = workflow.pre_review_retry_proof if kind == "pre-review" else workflow.gate_retry_proof
        seals.extend(retry_proof(str(contract), value, repo, previous_path, retry_binding, list(failure_paths.values())))
    scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
    manifest = workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
    sites = {path for path, digest in manifest["files"].items() if digest != workflow.state.MISSING}
    frozen = [str(contract), str(previous_path), previous["source_manifest"], gate_path, schedule_path,
              *seals, *(item["path"] for item in slices.values())]
    try:
        frozen_hashes = workflow.seal_files(frozen, value)
    except (OSError, ValueError):
        confirmed_failed_check(contract, operation_id, expected_sha256=failed_result_sha)
        raise
    if frozen_hashes.get(str(operations / (operation_id + "-result.json"))) != failed_result_sha:
        raise UnconfirmedFailedCheck(operation_id, observed, "Failed check result changed during attribution")
    return {"state_path": str(previous_path), "state_sha256": state_hash, "phase_id": result["phase_id"],
            "source_manifest": previous["source_manifest"], "failure_logs": failure_logs, "failure_paths": failure_paths,
            "failure_seals": sorted(set(seals)), "slice_gate_path": gate_path, "schedule_path": schedule_path,
            "schedule_sha256": plan["schedule_sha256"], "slices": slices, "sites": sites, "items": items,
            "owners": owners, "names": names, "source_scope": set(names.keys(previous.get("scope", []))),
            "frozen_hashes": frozen_hashes, "failed_result_sha256": failed_result_sha,
            "failed_retry": retry_binding, "groups": plan["groups"]}, None


def prompt(contract, value, repo, kind, context):
    payload = {"contract_path": str(contract), "repo": repo, "repo_path": value["repo_paths"][repo], "stage": kind,
               "state_path": context["state_path"], "state_sha256": context["state_sha256"],
               "source_manifest": context["source_manifest"], "failed_phase": context["phase_id"],
               "failure_logs": context["failure_logs"], "failure_evidence": context["failure_paths"],
               "captured_source_paths": sorted(context["sites"]), "artifact_hashes": context["frozen_hashes"],
               "failed_retry": context["failed_retry"],
               "read_excludes": workflow.repo_read_excludes(value, repo)}
    return ("RESULT_MODE=failed-check-attribution\nInspect the recorded failing checks and captured source independently. "
            "Do not edit files or execute commands. Attribute only an evidenced cause to captured source paths; "
            "return unverified when the cause is uncertain. Cite each failure's own log and each attributed path.\n"
            "Inputs (JSON):\n" + json.dumps(payload, ensure_ascii=True, sort_keys=True) + "\n")


def attribution_reconciliation(identifier, failed_phase_id, repo, kind, reason, observation=None):
    observation = observation if isinstance(observation, dict) else {"status": "unavailable"}
    return {"status": "uncertain", "stage": "slice-check-attribution", "repo": repo, "check_stage": kind,
            "phase_id": identifier, "failed_phase_id": failed_phase_id, "reason": reason,
            "observation": {**observation, "possibly_live": True},
            "reconciliation_required": True, "next_action": "observe"}


def advance(project_root, contract_path, repo, host, executable, *, kind, verify_models=True,
            observe_phase_id=None, failed_phase_id=None, before_dispatch=None, selected_failed_phase_id=None):
    observing = observe_phase_id is not None or failed_phase_id is not None
    try:
        return _advance(project_root, contract_path, repo, host, executable, kind=kind, verify_models=verify_models,
                        observe_phase_id=observe_phase_id, failed_phase_id=failed_phase_id, before_dispatch=before_dispatch,
                        selected_failed_phase_id=selected_failed_phase_id)
    except (OSError, ValueError, TypeError, KeyError) as error:
        if not observing:
            raise
        return attribution_reconciliation(observe_phase_id, failed_phase_id, repo, kind,
                                          "Attribution observation requires reconciliation: " + str(error))


def _advance(project_root, contract_path, repo, host, executable, *, kind, verify_models=True,
             observe_phase_id=None, failed_phase_id=None, before_dispatch=None, selected_failed_phase_id=None):
    """Start or rejoin one independent attribution; do not authorize any repair."""
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Failed-check attribution requires absolute paths")
    observing = observe_phase_id is not None or failed_phase_id is not None
    if observing and (not isinstance(observe_phase_id, str) or not isinstance(failed_phase_id, str)):
        raise ValueError("Observation requires the original attribution and failed-check operations")
    if selected_failed_phase_id is not None and (observing or not isinstance(selected_failed_phase_id, str)):
        raise ValueError("Selected failed check requires a fresh attribution")
    if observing:
        journal.validate_identifier(observe_phase_id)
        journal.validate_identifier(failed_phase_id)
        binding = runtime.state.controller_binding.current()
        if (not isinstance(binding, dict) or binding.get("contract_path") != str(contract)
                or not isinstance(binding.get("contract_sha256"), str)
                or re.fullmatch(r"[0-9a-f]{64}", binding["contract_sha256"]) is None):
            raise ValueError("Observation requires the original controller binding")
    def unconfirmed(error):
        status = unconfirmed_status(error)
        if observing:
            status = {**status, "status": "uncertain", "next_action": "observe", "reconciliation_required": True,
                      "phase_id": observe_phase_id, "failed_phase_id": error.operation,
                      "observation": {**status["observation"], "operation": error.operation},
                      "unresolved_operations": [{"operation": observe_phase_id,
                          "observation": {"status": "unavailable", "possibly_live": True},
                          "error": "Attribution cannot be reconciled until its failed check is verified"}]}
        return {**status, "repo": repo, "check_stage": kind}
    value = workflow.contract(str(contract))
    deadline = journal.autonomous_deadline(str(contract)) if observing else None
    if observing and deadline is None:
        raise ValueError("Observation requires the original autonomous deadline")
    def deadline_block():
        if not observing:
            return None
        current = journal.autonomous_deadline(str(contract))
        if current != deadline:
            raise ValueError("Autonomous deadline binding changed during attribution observation")
        if deadline is not None and datetime.now(timezone.utc) >= deadline:
            return {**attribution_reconciliation(observe_phase_id, failed_phase_id, repo, kind,
                        "Autonomous deadline reached while observing attribution"),
                    "deadline_at": deadline.isoformat()}
        return None
    expired = deadline_block()
    if expired is not None:
        return expired
    try:
        selected = failed_phase_id if observing else selected_failed_phase_id
        context, result = (prepare(project, contract, value, repo, kind, failed_phase_id=selected)
                           if selected is not None else prepare(project, contract, value, repo, kind))
    except UnconfirmedFailedCheck as error:
        return unconfirmed(error)
    if context is None:
        if observing:
            raise ValueError("Recorded failed check no longer supports attribution")
        return result
    identifier = "auto-slice-check-attribution-" + context["state_sha256"] + "-" + workflow.state.digest(
        {"phase": context["phase_id"], "failures": context["failure_paths"]})
    if observing and identifier != observe_phase_id:
        raise ValueError("Recorded attribution does not match the current failed-check evidence")
    if not observing and before_dispatch is not None:
        before_dispatch(repo, kind, identifier, context["phase_id"])
    operations = contract.parent / "operations"
    task_path = operations / (identifier + "-task.json")
    end_path = contract.parent / "telemetry" / (identifier + "-end.json")
    runtime.guard(contract, [project, Path(executable), operations, task_path, end_path])
    body = prompt(contract, value, repo, kind, context)
    dispatch_path = operations / (identifier + "-dispatch.json")
    runtime.guard(contract, [dispatch_path])
    for existing_path in (task_path, dispatch_path):
        if workflow.guarded_exists(existing_path, value):
            existing = workflow.guarded_load(existing_path, value)
            if not isinstance(existing, dict) or not isinstance(existing.get("prompt"), str) or not existing["prompt"].endswith(body):
                try:
                    observation = inspect_attribution(contract, operations, identifier)
                except (OSError, ValueError, TypeError, KeyError) as error:
                    observation = {"status": "unavailable", "reason": str(error)}
                reason = "Existing attribution task differs from the current failed-check evidence"
                if observing:
                    return attribution_reconciliation(identifier, failed_phase_id, repo, kind, reason, observation)
                return unconfirmed_status(UnconfirmedFailedCheck(identifier, observation, reason))
    try:
        confirmed_failed_check(contract, context["phase_id"], expected_sha256=context["failed_result_sha256"])
    except UnconfirmedFailedCheck as error:
        return unconfirmed(error)
    if not phase.artifact_exists(end_path):
        if not phase.artifact_exists(task_path):
            if observing:
                return {**unconfirmed_status(UnconfirmedFailedCheck(
                            identifier, {"status": "unavailable"}, "Original attribution task is unavailable")),
                        "repo": repo, "check_stage": kind, "failed_phase_id": failed_phase_id}
            if verify_models:
                review.ensure_models(project, contract, host)
            worker = phase.start(project, contract, identifier, "static-check", repo, host, executable, body,
                                 phase_fields={"action": kind})
            return {"status": "running", "stage": "slice-check-attribution", "phase_id": identifier,
                    "repo": repo, "check_stage": kind,
                    "worker_pid": worker["worker_pid"]}
        try:
            observed = phase.agent_operation.inspect(operations, identifier)
            if not isinstance(observed, dict) or observed.get("status") not in (
                    "running", "uncertain", "absent", "result", "recovered-result", "process-failed",
                    "invalid-result", "incomplete-result"):
                raise ValueError("Invalid attribution worker observation")
        except (OSError, ValueError, TypeError, KeyError) as error:
            return {**unconfirmed_status(UnconfirmedFailedCheck(
                        identifier, {"status": "unavailable", "reason": str(error)},
                        "Attribution worker operation cannot be verified")),
                    "repo": repo, "check_stage": kind,
                    **({"failed_phase_id": failed_phase_id} if observing else {})}
        if observed.get("status") in {"running", "uncertain"}:
            live = possibly_live(observed)
            if live:
                observed = {**observed, "possibly_live": True}
            expired = deadline_block()
            if expired is not None:
                return {**expired, "observation": {**observed, "possibly_live": True}}
            return {"status": observed["status"], "stage": "slice-check-attribution", "repo": repo,
                    "check_stage": kind, "phase_id": identifier, "observation": observed,
                    **({"failed_phase_id": failed_phase_id} if observing else {}),
                    "reason": observed.get("reason") or ("Attribution worker is running" if live else
                                                           "Attribution worker outcome is unconfirmed"),
                    "next_action": "observe" if live else "inspect-evidence",
                    "reconciliation_required": (observed["status"] == "uncertain"
                                                or observed.get("binding_status") == "unverified")}
        if observed.get("status") == "absent":
            return {**unconfirmed_status(UnconfirmedFailedCheck(
                        identifier, observed, "Attribution worker did not publish an intent")),
                    "repo": repo, "check_stage": kind,
                    **({"failed_phase_id": failed_phase_id} if observing else {})}
        process = observed.get("process")
        error = process.get("error") if isinstance(process, dict) else None
        if isinstance(error, str) and error.startswith("Agent preflight failed: "):
            raw = inspect_attribution(contract, operations, identifier)
            with workflow.state.open_directory(operations) as directory:
                if journal.confirmed_pre_dispatch_failure(directory, identifier, raw):
                    return {"status": "blocked", "stage": "slice-check-attribution", "phase_id": identifier,
                            "reason": "Attribution preflight refused dispatch; recovery requires reconciliation",
                            "observation": raw, "reconciliation_required": True, "next_action": "inspect-evidence",
                            **({"repo": repo, "check_stage": kind, "failed_phase_id": failed_phase_id}
                               if observing else {})}
        try:
            phase.agent_operation.require_phase_status(observed, "passed")
            outcome = "passed"
        except ValueError:
            outcome = "blocked"
        expired = deadline_block()
        if expired is not None:
            return expired
        if observing:
            finished = publish_observed_phase(project, contract, value, repo, kind, identifier, context, outcome, deadline)
        else:
            finished = phase.finish(project, contract, identifier, status=outcome)
        if finished["status"] != "recorded":
            return {"status": finished["status"], "stage": "slice-check-attribution", "phase_id": identifier,
                    **({"failed_phase_id": failed_phase_id, "repo": repo, "check_stage": kind} if observing else {})}
    expired = deadline_block()
    if expired is not None:
        return expired
    terminal_observation = require_current_attribution(contract, identifier) if observing else None
    result = finish(project, contract, value, repo, kind, identifier, context, body,
                    **({"observe_deadline": deadline, "verify_current_binding": True} if observing else {}))
    if observing and result.get("reconciliation_required") is True and result.get("phase_id") != identifier:
        return unconfirmed(UnconfirmedFailedCheck(result.get("phase_id"), result.get("observation"),
                                                  result.get("reason", "Failed check requires reconciliation")))
    return ({**result, "failed_phase_id": failed_phase_id, "observation": terminal_observation}
            if observing else result)


def verify_observation(contract, value, repo, kind, identifier, context, deadline, verify_locks):
    """Revalidate the selected operation and source at a publication boundary."""
    verify_locks()
    if journal.autonomous_deadline(str(contract)) != deadline:
        raise ValueError("Autonomous deadline binding changed before attribution publication")
    if deadline is not None and datetime.now(timezone.utc) >= deadline:
        raise ValueError("Autonomous deadline reached before attribution publication")
    require_current_attribution(contract, identifier)
    confirmed_failed_check(contract, context["phase_id"], expected_sha256=context["failed_result_sha256"])
    workflow.check_seals(context["frozen_hashes"], value)
    events = workflow.history(contract.parent / repo, value)
    if (not events or str(events[-1][1]) != context["state_path"]
            or workflow.guarded_sha(events[-1][1], value) != context["state_sha256"]):
        raise ValueError("Integrated repository changed before attribution publication")
    previous = events[-1][2]
    scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
    workflow.fresh(value, repo, context["source_manifest"], scope, previous.get("excludes", []))
    attempt = (gates.pre_review_attempt(contract, value, repo, context["state_sha256"]) if kind == "pre-review"
               else gates.gate_attempt(contract, value, repo, context["state_sha256"]))
    selected = "auto-" + kind + "-" + context["state_sha256"] + ("-retry-" + str(attempt) if attempt else "")
    if selected != context["phase_id"]:
        raise ValueError("Selected failed check changed before attribution publication")
    for slice_id, reference in context["slices"].items():
        history = workflow.history(contract.parent / repo / "slices" / slice_id, value)
        if (not history or str(history[-1][1]) != reference["path"]
                or workflow.guarded_sha(history[-1][1], value) != reference["sha256"]):
            raise ValueError("Accepted slice changed before attribution publication")
    if journal.autonomous_deadline(str(contract)) != deadline:
        raise ValueError("Autonomous deadline binding changed before attribution publication")
    if deadline is not None and datetime.now(timezone.utc) >= deadline:
        raise ValueError("Autonomous deadline reached before attribution publication")
    require_current_attribution(contract, identifier)
    verify_locks()


def publish_observed_phase(project, contract, value, repo, kind, identifier, context, outcome, deadline):
    """Publish the end of the original completed observer without starting a worker."""
    operations = contract.parent / "operations"
    output = contract.parent / "telemetry" / (identifier + "-end.json")
    dispatch_path = operations / (identifier + "-dispatch.json")
    runtime.guard(contract, [operations, dispatch_path, output])
    task = phase.agent_operation.load_task(operations, identifier, check_live_role=False)
    declaration, _ = journal.read(dispatch_path)
    if task.get("cwd") != str(project):
        raise ValueError("Attribution project differs from the original task")
    observed = phase.agent_operation.inspect(operations, identifier)
    phase.agent_operation.require_phase_status(observed, outcome)
    start, _ = journal.read(Path(task["phase_start_path"]))
    phase.agent_operation.validate_dispatch(task, declaration, start)
    inputs = workflow.seal_files([str(dispatch_path), str(operations / (identifier + "-task.json")),
                                  task["phase_start_path"]], value)
    fields = {key: start.get(key) for key in phase.START_FIELDS if key != "agent_id"}
    fields.update(status=outcome, end_reason="done" if outcome == "passed" else "unknown",
                  agent_id=(observed.get("agent") or {}).get("session_id", observed.get("session_id")),
                  session_id=start.get("session_id", ""), agent_operation_path=str(operations / (identifier + "-task.json")))
    record = {"phase_id": identifier, "event": "phase-end", "at": datetime.now(timezone.utc).isoformat(),
              **{key: item for key, item in fields.items() if item is not None}}
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    lock_paths = [Path(item["path"]) for item in locks]
    runtime.guard(contract, [*(path.parent for path in lock_paths), *lock_paths])
    descriptors = journal.acquire_repository_locks(locks, deadline=deadline.isoformat())
    try:
        with ExitStack() as stack:
            def before_link():
                verify_boundary = stack.enter_context(observation_publication_boundary(contract, value, deadline))
                def verify_locks():
                    runtime.guard(contract, [*(path.parent for path in lock_paths), *lock_paths])
                    journal.validate_lock_fds(locks, descriptors)
                    verify_boundary()
                verify_observation(contract, value, repo, kind, identifier, context, deadline, verify_locks)
                workflow.check_seals(inputs, value)
                workflow.check_seals(record["agent_operation_artifact_hashes"], value)
                stack.enter_context(observation_stop_boundary(contract))
                verify_locks()
            try:
                published = workflow.phase_from_record(str(contract), record, str(output), before_link=before_link,
                                                       lock_deadline=deadline, use_environment_session=False)
            except FileExistsError:
                # Another observer may have published while we waited for the
                # repository lock. Validate and reuse that same boundary.
                if not phase.artifact_exists(output):
                    raise
                return phase.finish(project, contract, identifier, status=outcome)
        return {"status": "recorded", "phase": published, "observation": observed}
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def finish(project, contract, value, repo, kind, identifier, context, body, *, observe_deadline=None,
           verify_current_binding=False):
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    lock_paths = [Path(item["path"]) for item in locks]
    if verify_current_binding:
        runtime.guard(contract, [*(path.parent for path in lock_paths), *lock_paths])
    deadline = journal.autonomous_deadline(str(contract))
    if verify_current_binding and deadline != observe_deadline:
        raise ValueError("Autonomous deadline binding changed before attribution publication")
    descriptors = journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None)
    try:
        try:
            boundary = (observation_publication_boundary(contract, value, deadline)
                        if verify_current_binding else nullcontext(None))
            with boundary as verify_boundary_locks:
                def verify_locks():
                    runtime.guard(contract, [*(path.parent for path in lock_paths), *lock_paths])
                    journal.validate_lock_fds(locks, descriptors)
                    verify_boundary_locks()
                return finish_locked(project, contract, value, repo, kind, identifier, context, body,
                                     observe_deadline=observe_deadline, verify_current_binding=verify_current_binding,
                                     verify_locks=verify_locks if verify_current_binding else None)
        except (OSError, ValueError):
            try:
                confirmed_failed_check(contract, context["phase_id"], expected_sha256=context["failed_result_sha256"])
            except UnconfirmedFailedCheck as error:
                return {**unconfirmed_status(error), "repo": repo, "check_stage": kind}
            raise
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def finish_locked(project, contract, value, repo, kind, identifier, context, body, *, observe_deadline=None,
                  verify_current_binding=False, verify_locks=None):
    publication_hashes = None
    def verify_observation_boundary():
        if not verify_current_binding:
            return
        verify_observation(contract, value, repo, kind, identifier, context, observe_deadline, verify_locks)
        if publication_hashes is not None:
            workflow.check_seals(publication_hashes, value)
        verify_locks()
    verify_observation_boundary()
    workflow.check_seals(context["frozen_hashes"], value)
    events = workflow.history(contract.parent / repo, value)
    if not events or str(events[-1][1]) != context["state_path"] or workflow.guarded_sha(events[-1][1], value) != context["state_sha256"]:
        raise ValueError("Integrated repository changed during attribution")
    previous = events[-1][2]
    scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
    manifest = workflow.fresh(value, repo, context["source_manifest"], scope, previous.get("excludes", []))
    for slice_id, reference in context["slices"].items():
        history = workflow.history(contract.parent / repo / "slices" / slice_id, value)
        if (not history or str(history[-1][1]) != reference["path"]
                or workflow.guarded_sha(history[-1][1], value) != reference["sha256"]):
            raise ValueError("Accepted slice changed during attribution")
    for path in context["failure_paths"].values():
        workflow.gate_failure_proof(value, repo, path, previous)
    operations = contract.parent / "operations"
    start_path = contract.parent / "telemetry" / (identifier + "-start.json")
    end_path = contract.parent / "telemetry" / (identifier + "-end.json")
    dispatch_path = operations / (identifier + "-dispatch.json")
    task_path = operations / (identifier + "-task.json")
    runtime.guard(contract, [start_path, end_path, dispatch_path, task_path])
    start, start_sha = journal.read(start_path)
    end, end_sha = journal.read(end_path)
    task_record, task_sha = journal.read(task_path)
    task = phase.agent_operation.load_task(operations, identifier, check_live_role=False, expected_task=task_record)
    dispatch, dispatch_sha = journal.read(dispatch_path)
    phase.agent_operation.validate_dispatch(task, dispatch, start)
    anchor, prefix = phase.static_check_anchor(contract, repo, kind)
    identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo, "phase_id": identifier,
                "phase": "static-check", "action": kind, "slice_id": None}
    if (task.get("role") != "plan-checker" or task.get("session_id") is not None
            or task.get("cwd") != str(project) or task.get("prompt") != prefix + body
            or any(start.get(key) != expected or end.get(key) != expected for key, expected in {**identity, **anchor}.items())
            or start.get("event") != "phase-start" or end.get("event") != "phase-end"
            or end.get("start_sha256") != start_sha):
        raise ValueError("Attribution checker does not bind the failed source and task")
    if end.get("status") != "passed":
        return {"status": "blocked", "stage": "slice-check-attribution", "phase_id": identifier,
                "reason": "Independent failed-check attribution did not complete"}
    for boundary in (start, end):
        source = boundary.get("review_source")
        if (not isinstance(source, dict) or source.get("state_sha256") != context["state_sha256"]
                or source.get("contract_sha256") != workflow.guarded_sha(contract, value)
                or not isinstance(source.get("manifest"), dict)):
            raise ValueError("Attribution source boundary changed")
        workflow.state.match_source(source["manifest"], manifest, workflow.repo_read_excludes(value, repo))
    if not (workflow.timestamp(previous["at"]) <= workflow.timestamp(start["at"])
            <= workflow.timestamp(start["review_source"].get("observed_at")) <= workflow.timestamp(end["at"])
            <= workflow.timestamp(end["review_source"].get("observed_at"))):
        raise ValueError("Attribution source boundaries have invalid times")
    operation_paths = workflow.agent_operation_seals(str(contract), value, end)
    if not operation_paths:
        raise ValueError("Attribution checker lacks operation evidence")
    observed = phase.agent_operation.inspect(operations, identifier, recorded_end=end)
    if observed.get("status") not in {"result", "recovered-result"}:
        return {"status": "blocked", "stage": "slice-check-attribution", "phase_id": identifier,
                "reason": "Independent failed-check attribution result is unavailable"}
    agent = observed.get("agent", {})
    if agent.get("status") != "completed" or agent.get("session_id") != end.get("agent_id"):
        raise ValueError("Attribution checker identity changed")
    workflow.require_independent_checker(value, agent.get("session_id"))
    response = load("slice_failed_check_result").decode(agent.get("result"), context["failure_logs"], context["sites"])
    if response.get("status") in {"blocked", "interrupted", "failed"}:
        return {"status": "blocked", "stage": "slice-check-attribution", "phase_id": identifier, "reason": response["reason"]}
    routed = load("slice_failed_check_routing").route(response["checks"], set(context["failure_logs"]), context["items"],
                    context["owners"], context["names"], context["source_scope"], workflow=workflow, groups=context["groups"])
    paths = [contract, Path(context["state_path"]), Path(context["source_manifest"]), Path(context["slice_gate_path"]),
             Path(context["schedule_path"]), start_path, end_path, dispatch_path, *(Path(path) for path in operation_paths),
             *(Path(path) for path in context["failure_seals"]), *(Path(item["path"]) for item in context["slices"].values())]
    record = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "stage": kind,
              "state_path": context["state_path"], "state_sha256": context["state_sha256"],
              "failed_phase": context["phase_id"], "attribution_phase": identifier, "checker_agent_id": agent["session_id"],
              "failure_paths": context["failure_paths"], "failed_retry": context["failed_retry"],
              "slice_states": context["slices"], "routing": routed,
              "artifact_hashes": workflow.seal_files([str(path) for path in paths], value)}
    validated = ({str(start_path): start_sha, str(end_path): end_sha, str(task_path): task_sha,
                  str(dispatch_path): dispatch_sha}, context["frozen_hashes"], end["agent_operation_artifact_hashes"])
    for seals in validated:
        if any(record["artifact_hashes"].get(path) != digest for path, digest in seals.items()):
            raise ValueError("Attribution evidence changed between validation and sealing")
    publication_hashes = record["artifact_hashes"]
    directory = contract.parent / repo / "failed-check-attribution"
    path = directory / (identifier + ".json")
    runtime.guard(contract, [directory, path])
    with workflow.state.open_directory(directory, create=True):
        pass
    with ExitStack() as publication:
        def verify_before_link():
            verify_observation_boundary()
            publication.enter_context(observation_stop_boundary(contract))
            verify_locks()
        try:
            journal.publish(path, record, policy_contract=str(contract),
                            **({"before_link": verify_before_link} if verify_current_binding else {}))
        except FileExistsError:
            existing, _ = journal.read(path)
            if existing != record:
                raise ValueError("Failed-check attribution changed")
    return {"status": "attributed" if routed["status"] == "ready" else "blocked",
            "stage": "slice-check-attribution", "phase_id": identifier, "attribution_path": str(path),
            "attribution_sha256": workflow.guarded_sha(path, value), "routing": routed,
            **({"reason": "Independent observation cannot identify one scoped original writer"}
               if routed["status"] != "ready" else {})}
