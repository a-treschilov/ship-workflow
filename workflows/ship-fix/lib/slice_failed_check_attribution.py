"""Independently attribute a failed whole-repository check to accepted slice source."""

import importlib.util
import json
import os
from pathlib import Path
import re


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


def prepare(project, contract, value, repo, kind):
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
    result = gates.advance(project, contract, repo, kind=kind)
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


def advance(project_root, contract_path, repo, host, executable, *, kind, verify_models=True):
    """Start or rejoin one independent attribution; do not authorize any repair."""
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Failed-check attribution requires absolute paths")
    value = workflow.contract(str(contract))
    try:
        context, result = prepare(project, contract, value, repo, kind)
    except UnconfirmedFailedCheck as error:
        return {**unconfirmed_status(error), "repo": repo, "check_stage": kind}
    if context is None:
        return result
    identifier = "auto-slice-check-attribution-" + context["state_sha256"] + "-" + workflow.state.digest(
        {"phase": context["phase_id"], "failures": context["failure_paths"]})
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
                return unconfirmed_status(UnconfirmedFailedCheck(identifier, observation,
                    "Existing attribution task differs from the current failed-check evidence"))
    try:
        confirmed_failed_check(contract, context["phase_id"], expected_sha256=context["failed_result_sha256"])
    except UnconfirmedFailedCheck as error:
        return {**unconfirmed_status(error), "repo": repo, "check_stage": kind}
    if not phase.artifact_exists(end_path):
        if not phase.artifact_exists(task_path):
            if verify_models:
                review.ensure_models(project, contract, host)
            worker = phase.start(project, contract, identifier, "static-check", repo, host, executable, body,
                                 phase_fields={"action": kind})
            return {"status": "running", "stage": "slice-check-attribution", "phase_id": identifier,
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
                    "repo": repo, "check_stage": kind}
        if observed.get("status") in {"running", "uncertain"}:
            live = possibly_live(observed)
            if live:
                observed = {**observed, "possibly_live": True}
            return {"status": observed["status"], "stage": "slice-check-attribution", "repo": repo,
                    "check_stage": kind, "phase_id": identifier, "observation": observed,
                    "reason": observed.get("reason") or ("Attribution worker is running" if live else
                                                           "Attribution worker outcome is unconfirmed"),
                    "next_action": "observe" if live else "inspect-evidence",
                    "reconciliation_required": observed["status"] == "uncertain"}
        if observed.get("status") == "absent":
            return {**unconfirmed_status(UnconfirmedFailedCheck(
                        identifier, observed, "Attribution worker did not publish an intent")),
                    "repo": repo, "check_stage": kind}
        process = observed.get("process")
        error = process.get("error") if isinstance(process, dict) else None
        if isinstance(error, str) and error.startswith("Agent preflight failed: "):
            raw = inspect_attribution(contract, operations, identifier)
            with workflow.state.open_directory(operations) as directory:
                if journal.confirmed_pre_dispatch_failure(directory, identifier, raw):
                    return {"status": "blocked", "stage": "slice-check-attribution", "phase_id": identifier,
                            "reason": "Attribution preflight refused dispatch; recovery requires reconciliation",
                            "observation": raw, "reconciliation_required": True, "next_action": "inspect-evidence"}
        try:
            phase.agent_operation.require_phase_status(observed, "passed")
            outcome = "passed"
        except ValueError:
            outcome = "blocked"
        finished = phase.finish(project, contract, identifier, status=outcome)
        if finished["status"] != "recorded":
            return {"status": finished["status"], "stage": "slice-check-attribution", "phase_id": identifier}
    return finish(project, contract, value, repo, kind, identifier, context, body)


def finish(project, contract, value, repo, kind, identifier, context, body):
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    deadline = journal.autonomous_deadline(str(contract))
    descriptors = journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None)
    try:
        try:
            return finish_locked(project, contract, value, repo, kind, identifier, context, body)
        except (OSError, ValueError):
            try:
                confirmed_failed_check(contract, context["phase_id"], expected_sha256=context["failed_result_sha256"])
            except UnconfirmedFailedCheck as error:
                return {**unconfirmed_status(error), "repo": repo, "check_stage": kind}
            raise
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def finish_locked(project, contract, value, repo, kind, identifier, context, body):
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
    runtime.guard(contract, [start_path, end_path, dispatch_path])
    start, start_sha = journal.read(start_path)
    end, _ = journal.read(end_path)
    task = phase.agent_operation.load_task(operations, identifier, check_live_role=False)
    dispatch, _ = journal.read(dispatch_path)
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
    directory = contract.parent / repo / "failed-check-attribution"
    path = directory / (identifier + ".json")
    runtime.guard(contract, [directory, path])
    with workflow.state.open_directory(directory, create=True):
        pass
    try:
        journal.publish(path, record, policy_contract=str(contract))
    except FileExistsError:
        existing, _ = journal.read(path)
        if existing != record:
            raise ValueError("Failed-check attribution changed")
    return {"status": "attributed" if routed["status"] == "ready" else "blocked",
            "stage": "slice-check-attribution", "phase_id": identifier, "attribution_path": str(path),
            "attribution_sha256": workflow.guarded_sha(path, value), "routing": routed,
            **({"reason": "Independent observation cannot identify one scoped original writer"}
               if routed["status"] != "ready" else {})}
