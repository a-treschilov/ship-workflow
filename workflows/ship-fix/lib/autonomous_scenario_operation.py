"""Prepare and revalidate a locked worker for an autonomous fix scenario.

The worker's output is an observation, not yet lifecycle evidence. A consumer
must authenticate the journal and seal its artifacts before authorizing edits.
"""

import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import threading


def load(name):
    spec = importlib.util.spec_from_file_location("ship_scenario_operation_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Recovery audits may supply an already guarded workflow and inherited policy.
if "_scenario_context" in globals():
    workflow, journal, runtime = _scenario_context
else:
    gates = load("autonomous_gates")
    workflow, journal, runtime = gates.workflow, gates.journal, gates.runtime
retirement = load("preintent_retirement")
RUNNER = ".agents/workflows/ship-fix/scripts/ship_run_checks.py"


def retirement_paths(contract, identifier):
    operations = contract.parent / "operations"
    return [operations / (identifier + suffix) for suffix in
            ("-scenario-retired.json", "-scenario-task.json", "-worker-request.json", "-worker-stderr")]


def retirement_decision(project, contract, value, saved, *, historical=False, deadline=None):
    """Authenticate a launch that never published an intent and retain its diagnostic."""
    identifier = saved["id"]
    marker, task_path, request_path, diagnostic = retirement_paths(contract, identifier)
    runtime.guard(contract, [marker, task_path, request_path, diagnostic])
    for path in (marker, task_path, request_path, diagnostic):
        workflow.guard_path(path, value)
    expected = task(project, contract, value, saved["repo"], saved["boundary"], saved["attempt"],
                    historical=historical, bound_states=saved.get("states") if historical and saved["boundary"] == "after" else None)
    stored, _ = journal.read(task_path)
    request, _ = journal.read(request_path)
    if saved != expected or stored != expected or not isinstance(request, dict):
        raise ValueError("Scenario retirement task changed")
    expected_request = {"schema_version": 1, "id": identifier, "argv": saved["argv"], "cwd": str(project),
                        "stdin_sha256": None, "locks": saved["locks"], "policy_contract": str(contract),
                        "deadline": request.get("deadline")}
    if not journal.worker_launch_matches(request, expected_request, request_path,
                                         inherited_policy=value.get("_read_policy", ()),
                                         expected_sha256=value.get("_expected_contract_sha256"),
                                         live=not historical) or not isinstance(request.get("deadline"), str):
        raise ValueError("Scenario retirement launch differs from its task")
    journal.validate_deadline(request["deadline"], saved["locks"])
    if deadline is not None and request["deadline"] != deadline.isoformat():
        raise ValueError("Scenario retirement deadline changed")
    with journal.open_regular(diagnostic) as handle:
        if not handle.read():
            raise ValueError("Scenario worker has no failure diagnostic")
    return {"schema_version": 1, "phase_id": identifier, "task_sha256": workflow.guarded_sha(task_path, value),
            "request_sha256": workflow.guarded_sha(request_path, value),
            "diagnostic_sha256": workflow.guarded_sha(diagnostic, value)}


def validate_retirement(project, contract, value, saved, *, historical=False, deadline=None):
    paths = retirement_paths(contract, saved["id"])
    runtime.guard(contract, paths)
    for path in paths:
        workflow.guard_path(path, value)
    recorded, _ = journal.read(paths[0])
    if recorded != retirement_decision(project, contract, value, saved, historical=historical, deadline=deadline):
        raise ValueError("Scenario retirement evidence changed")
    operations = contract.parent / "operations"
    runtime.guard(contract, [operations, project, *(operations / (saved["id"] + suffix) for suffix in
        (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr",
         "-worker-stderr", "-worker-request.json", "-scenario-task.json", "-scenario-retired.json"))])
    for path in [operations, project, *(operations / (saved["id"] + suffix) for suffix in
            (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr",
             "-worker-stderr", "-worker-request.json", "-scenario-task.json", "-scenario-retired.json"))]:
        workflow.guard_path(path, value)
    journal.guard_operation(str(contract), operations, saved["id"], project)
    observed = journal.inspect(operations, saved["id"])
    if observed.get("status") == "running":
        raise BlockingIOError("Scenario worker is still running")
    if observed.get("status") != "absent":
        raise ValueError("Retired scenario worker has an intent")
    result = [str(path) for path in paths]
    launch = workflow.guarded_load(paths[2], value)
    if isinstance(launch, dict) and "worker_binding_sha256" in launch:
        binding = operations / (saved["id"] + "-worker-binding.json")
        workflow.guard_path(binding, value)
        result.append(str(binding))
    return result


def prior_retirements(project, contract, value, saved, *, historical=False, deadline=None):
    paths = []
    retired = 0
    if saved["attempt"] and deadline is None:
        deadline = journal.autonomous_deadline(str(contract))
    for number in range(saved["attempt"]):
        prior = task(project, contract, value, saved["repo"], saved["boundary"], number, historical=historical,
                     bound_states=saved.get("states") if historical and saved["boundary"] == "after" else None)
        marker = retirement_paths(contract, prior["id"])[0]
        runtime.guard(contract, [marker])
        if workflow.guarded_exists(marker, value):
            retired += 1
            if retired > value["autonomy"].get("technical_retries", 0):
                raise ValueError("Scenario technical retry budget exceeded")
            paths.extend(validate_retirement(project, contract, value, prior, historical=historical, deadline=deadline))
        else:
            workflow.guard_path(Path(__file__).with_name("recovery_ledger.py"), value)
            workflow.guard_path(Path(__file__).with_name("recovery_probe.py"), value)
            recovered = load("recovery_ledger").successful(contract, value, saved["repo"],
                            prior["states"][saved["repo"]]["state_sha256"], prior["id"],
                            workflow=workflow, journal=journal, runtime=runtime, live=not historical)
            if recovered is None:
                raise ValueError("Scenario retry lacks a retired launch or confirmed recovery")
            paths.extend(recovered["paths"])
    return paths


def select_attempt(project, contract, value, repo, boundary, *, deadline=None):
    limit = value["autonomy"].get("technical_retries", 0)
    recovery_limit = value["autonomy"].get("recovery_retries", 0)
    retired = 0
    for number in range(limit + recovery_limit + 1):
        saved = task(project, contract, value, repo, boundary, number)
        marker = retirement_paths(contract, saved["id"])[0]
        runtime.guard(contract, [marker])
        if workflow.guarded_exists(marker, value):
            validate_retirement(project, contract, value, saved, deadline=deadline)
            if retired == limit:
                return None
            retired += 1
            continue
        if recovery_limit:
            workflow.guard_path(Path(__file__).with_name("recovery_ledger.py"), value)
            workflow.guard_path(Path(__file__).with_name("recovery_probe.py"), value)
        recovered = (load("recovery_ledger").successful(contract, value, repo, saved["states"][repo]["state_sha256"],
                        saved["id"], workflow=workflow, journal=journal, runtime=runtime, live=True)
                     if recovery_limit else None)
        if recovered is None:
            return saved
    raise ValueError("Scenario retry selection failed")


def retire_unstarted(project, contract, value, saved, deadline):
    identifier = saved["id"]
    marker = retirement_paths(contract, identifier)[0]
    return retirement.record(contract, value, identifier, marker,
        lambda: retirement_decision(project, contract, value, saved, deadline=deadline),
        workflow=workflow, journal=journal)


def operation_artifacts(contract, value, identifier):
    """Select the actual terminal record, or the bound exited-process observation."""
    operations = contract.parent / "operations"
    required = [operations / (identifier + suffix) for suffix in
                ("-scenario-task.json", "-intent.json", "-stdout", "-stderr")]
    result = operations / (identifier + "-result.json")
    process = [operations / (identifier + suffix) for suffix in ("-process.json", "-process-end.json")]
    request = operations / (identifier + "-worker-request.json")
    binding = operations / (identifier + "-worker-binding.json")
    handoff = operations / (identifier + "-handoff-complete.json")
    failed_handoff = operations / (identifier + "-handoff-failure.json")
    runtime.guard(contract, [*required, result, *process, request, binding, handoff, failed_handoff])
    for path in (*required, result, *process, request, binding, handoff, failed_handoff):
        workflow.guard_path(path, value)
    if workflow.guarded_exists(result, value):
        required.append(result)
        required.extend(path for path in process if workflow.guarded_exists(path, value))
    else:
        required.extend(process)
    if workflow.guarded_exists(request, value):
        required.append(request)
    intent, _ = journal.read(operations / (identifier + "-intent.json"))
    if isinstance(intent, dict) and "worker_binding_sha256" in intent:
        workflow.require(workflow.guarded_exists(request, value) and workflow.guarded_exists(binding, value),
                         "Scenario operation worker binding is missing")
        request_record, _ = journal.read(request)
        digest = workflow.guarded_sha(binding, value)
        binding_record, _ = journal.read(binding)
        workflow.require(isinstance(binding_record, dict)
                         and set(binding_record) == {"schema_version", "id", "contract_path", "contract_sha256", "binding_sha256"}
                         and binding_record.get("schema_version") == 1 and binding_record.get("id") == identifier
                         and binding_record.get("contract_path") == str(contract)
                         and all(isinstance(binding_record.get(key), str)
                                 and re.fullmatch(r"[0-9a-f]{64}", binding_record[key])
                                 for key in ("contract_sha256", "binding_sha256")),
                         "Invalid scenario operation controller binding")
        workflow.require(isinstance(request_record, dict) and intent["worker_binding_sha256"] == digest
                         and request_record.get("worker_binding_sha256") == digest,
                         "Scenario operation worker binding changed")
        required.append(binding)
    if isinstance(intent, dict) and intent.get("binding_handoff_required") is True:
        workflow.require(not workflow.guarded_exists(failed_handoff, value), "Scenario operation handoff failed")
        workflow.require(workflow.guarded_exists(handoff, value), "Scenario operation handoff confirmation is missing")
        confirmation, _ = journal.read(handoff)
        workflow.require(isinstance(confirmation, dict) and set(confirmation) ==
                         {"schema_version", "id", "intent_sha256", "binding_sha256"}
                         and confirmation.get("schema_version") == 1 and confirmation.get("id") == identifier
                         and confirmation.get("intent_sha256") == workflow.guarded_sha(operations / (identifier + "-intent.json"), value)
                         and isinstance(confirmation.get("binding_sha256"), str)
                         and re.fullmatch(r"[0-9a-f]{64}", confirmation["binding_sha256"]),
                         "Scenario operation handoff confirmation differs")
        workflow.require("worker_binding_sha256" in intent
                         and confirmation["binding_sha256"] == binding_record["binding_sha256"],
                         "Scenario operation handoff does not bind its worker policy")
        required.append(handoff)
    return required


def task(project, contract, value, repo, boundary, attempt, *, historical=False, bound_states=None):
    """Derive the worker request only from the contract and current histories."""
    if value.get("workflow") != "fix" or value.get("acceptance", {}).get("mode") != "scenario-probe":
        raise ValueError("Scenario operation requires an autonomous scenario-probe fix")
    if boundary not in {"before", "after"} or repo not in value["acceptance"]["scenario_probes"]:
        raise ValueError("Invalid scenario operation boundary or repository")
    if historical and boundary == "after" and (not isinstance(bound_states, dict)
                                               or set(bound_states) != set(value["acceptance"]["scenario_probes"])):
        raise ValueError("Historical final scenario needs every bound repository state")
    limit = value["autonomy"].get("technical_retries", 0) + value["autonomy"].get("recovery_retries", 0)
    if type(attempt) is not int or not 0 <= attempt <= limit:
        raise ValueError("Scenario operation exceeds its retry budget")
    participants = sorted(value["acceptance"]["scenario_probes"])
    observations = {}
    for participant in participants:
        events = workflow.history(contract.parent / participant, value)
        if not events or events[0][2].get("status") != "initialized" or (
                boundary == "before" and not historical and events[-1][2].get("status") != "initialized"):
            raise ValueError("Every scenario repository must be initialized before the first probe")
        if not historical:
            workflow.validate_history(str(contract), participant, inherited_policy=workflow.read_policy(value))
        if historical and boundary == "after":
            reference = bound_states[participant]
            if (not isinstance(reference, dict) or set(reference) != {"state_path", "state_sha256"}
                    or not isinstance(reference["state_path"], str)):
                raise ValueError("Invalid historical scenario state reference")
            matches = [event for event in events if str(event[1]) == reference["state_path"]]
            if len(matches) != 1 or workflow.guarded_sha(matches[0][1], value) != reference["state_sha256"]:
                raise ValueError("Historical scenario state is not in the repository history")
            path, previous = matches[0][1:]
        else:
            path, previous = (events[0] if historical else events[-1])[1:]
        if participant == repo and boundary == "after" and previous.get("status") != "gates-passed":
            raise ValueError("Final scenario probe requires gates-passed source")
        scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
        if not historical:
            workflow.fresh(value, participant, previous["source_manifest"], scope, previous.get("excludes", []))
        observations[participant] = {"state_path": str(path), "state_sha256": workflow.guarded_sha(path, value)}
    roots = [value["repo_paths"][participant] for participant in participants]
    for root in roots:
        workflow.state.guard_excluded_paths(Path(root), workflow.read_policy(value), pinned=bool(workflow.read_policy(value)))
    locks = journal.repository_locks.paths(roots, write=True)
    if len(locks) != len(roots):
        raise ValueError("Scenario repository locks overlap")
    digest = workflow.state.digest({"repo": repo, "boundary": boundary, "states": observations})
    identifier = "auto-scenario-" + digest + ("-retry-" + str(attempt) if attempt else "")
    directory = contract.parent / "scenario-observations" / repo / identifier
    argv = [sys.executable, "-I", "-B", RUNNER, "scenario-observe", "--contract", str(contract),
            "--repo", repo, "--boundary", boundary, "--out-dir", str(directory)]
    return {"schema_version": 1, "id": identifier, "contract_path": str(contract),
            "contract_sha256": workflow.guarded_sha(contract, value), "repo": repo, "boundary": boundary,
            "attempt": attempt, "states": observations, "cwd": str(project), "argv": argv, "locks": locks}


def preflight(contract_path, identifier, argv, cwd, stdin, locks):
    """Reconstruct the task after the worker has acquired all repository locks."""
    contract, project = Path(contract_path), Path(cwd)
    task_path = contract.parent / "operations" / (identifier + "-scenario-task.json")
    runtime.guard(contract, [task_path, project, project / RUNNER, *(Path(item["path"]) for item in locks)])
    saved, _ = journal.read(task_path)
    if not isinstance(saved, dict):
        raise ValueError("Invalid scenario worker task")
    value = workflow.contract(str(contract))
    expected = task(project, contract, value, saved.get("repo"), saved.get("boundary"), saved.get("attempt"))
    if (saved != expected or identifier != expected["id"] or argv != expected["argv"]
            or locks != expected["locks"] or stdin is not None):
        raise ValueError("Scenario worker differs from its locked contract and source")


def validate_finished(project, contract, value, saved, *, historical=False, fresh_inputs=False):
    """Authenticate a finished observation while its predecessor is current.

    For a current observation the caller must hold the task's repository locks
    throughout validation and any resulting transition. Historical mode checks
    the original initialized states and sealed snapshots rather than comparing
    them to the edited source or current inputs. Its caller must independently
    validate lifecycle history and its inherited seals. This publishes no transition.
    """
    expected = task(project, contract, value, saved["repo"], saved["boundary"], saved["attempt"], historical=historical,
                    bound_states=saved.get("states") if historical and saved["boundary"] == "after" else None)
    if saved != expected:
        raise ValueError("Scenario task no longer matches the current source")
    identifier = expected["id"]
    operations = contract.parent / "operations"
    for path in (contract, operations, project, *(operations / (identifier + suffix) for suffix in
            (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr",
             "-worker-stderr", "-worker-request.json", "-scenario-task.json", "-scenario-retired.json"))):
        workflow.guard_path(path, value)
    journal.guard_operation(str(contract), operations, identifier, project)
    observed = journal.inspect(operations, identifier)
    intent = observed.get("intent", {})
    finished = observed.get("status") == "finished"
    process = observed.get("process", {})
    recovered = (observed.get("status") == "uncertain" and process.get("status") == "exited"
                 and not process.get("deadline_expired")
                 and all(journal.file_sha256(operations / (identifier + suffix)) == process.get(key)
                         for suffix, key in (("-stdout", "stdout_sha256"), ("-stderr", "stderr_sha256"))))
    if ((not finished and not recovered)
            or (finished and (observed.get("result", {}).get("exit_code") not in {0, 1}
                              or observed.get("result", {}).get("error") is not None))
            or intent.get("schema_version") != 1 or intent.get("id") != identifier
            or intent.get("argv") != expected["argv"] or intent.get("cwd") != str(project)
            or intent.get("stdin_sha256") is not None or intent.get("locks") != expected["locks"]
            or intent.get("policy_contract") != str(contract)):
        raise ValueError("Scenario worker has no authenticated finished result")
    load("check_handoff_evidence").paths(contract, value, identifier, workflow=workflow)
    output = operations / (identifier + "-stdout")
    directory = contract.parent / "scenario-observations" / saved["repo"] / identifier
    record_path = directory / "observation.json"
    runtime.guard(contract, [output, record_path])
    workflow.guard_path(output, value)
    with journal.open_regular(output) as handle:
        summary = json.load(handle)
    record = workflow.guarded_load(record_path, value)
    if (not isinstance(summary, dict) or summary.get("observation_path") != str(record_path)
            or summary.get("observation_sha256") != workflow.guarded_sha(record_path, value)
            or not isinstance(record, dict) or summary.get("status") != record.get("status")):
        raise ValueError("Scenario observation does not match the worker output")
    probe = value["acceptance"]["scenario_probes"][saved["repo"]]
    own_state = expected["states"][saved["repo"]]
    identity = {"schema_version": 2, "run_id": value["run_id"], "repo": saved["repo"],
                "boundary": saved["boundary"], "scenario": value["acceptance"]["original_scenario"],
                "probe_sha256": workflow.state.digest(probe), "contract_sha256": expected["contract_sha256"],
                **own_state, "before_manifest": str(directory / "before.json"),
                "after_manifest": str(directory / "after.json"), "stdout_log": str(directory / "stdout.log"),
                "stderr_log": str(directory / "stderr.log")}
    if any(record.get(key) != item for key, item in identity.items()):
        raise ValueError("Scenario observation identity changed")
    seals = record.get("artifact_hashes")
    required = {record["before_manifest"], record["after_manifest"], record["stdout_log"], record["stderr_log"]}
    if not isinstance(seals, dict) or not required <= seals.keys():
        raise ValueError("Scenario observation lacks artifact seals")
    workflow.check_seals(seals, value)
    if record.get("before_sha256") != seals[record["before_manifest"]]:
        raise ValueError("Scenario initial source seal changed")
    scenario_ids = set(value["acceptance"]["criterion_ids"])
    dependencies = {other for criterion in value["criteria"]
                    if criterion["id"] in scenario_ids and saved["repo"] in criterion["repos"]
                    for other in criterion["repos"]} - {saved["repo"]}
    captured = record.get("dependencies")
    if not isinstance(captured, dict) or set(captured) != dependencies:
        raise ValueError("Scenario dependency observations do not match the scenario")
    for participant, item in captured.items():
        if (not isinstance(item, dict)
                or any(item.get(key) != reference for key, reference in expected["states"][participant].items())
                or item.get("before_manifest") not in seals or item.get("after_manifest") not in seals
                or item.get("before_sha256") != seals[item["before_manifest"]]):
            raise ValueError("Scenario dependency observation changed")
    local = [path for path in probe.get("input_paths", []) if path not in probe.get("external_input_stores", {})]
    if local:
        reference = record.get("local_input_binding")
        if (not isinstance(reference, dict) or reference.get("path") != str(directory / "inputs/manifest.json")
                or reference.get("sha256") != seals.get(reference.get("path"))):
            raise ValueError("Scenario local input binding changed")
        rows = workflow.guarded_load(reference["path"], value)
        if (not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)
                or [row.get("path") for row in rows] != local
                or any(row.get("snapshot") not in seals or seals[row["snapshot"]] != row.get("sha256") for row in rows)):
            raise ValueError("Scenario local input snapshot changed")
        if not historical or fresh_inputs:
            workflow._check_inputs.check_inputs_unchanged([reference["path"]], value)
    if probe.get("external_input_stores"):
        bindings = record.get("input_bindings")
        if not isinstance(bindings, dict) or set(bindings) != {"before", "after"}:
            raise ValueError("Scenario external inputs lack observations")
        observed_inputs = []
        for boundary in ("before", "after"):
            reference = bindings[boundary]
            if (not isinstance(reference, dict) or not isinstance(reference.get("path"), str)
                    or reference.get("sha256") != seals.get(reference.get("path"))
                    or reference.get("path") not in seals):
                raise ValueError("Scenario external input observation changed")
            item = workflow.guarded_load(reference["path"], value)
            if (item.get("run_id") != value["run_id"] or item.get("repo") != saved["repo"]
                    or item.get("check_id") != "scenario.probe" or item.get("boundary") != boundary):
                raise ValueError("Scenario external input observation has the wrong identity")
            observed_inputs.append(item.get("inputs"))
        if observed_inputs[0] != observed_inputs[1] or not isinstance(observed_inputs[0], list):
            raise ValueError("Scenario external inputs changed during observation")
        persistent = [{**row, "directories": [entry[:2] for entry in row["directories"]]} for row in observed_inputs[0]]
        if (not historical or fresh_inputs) and persistent != workflow._check_inputs.external_input_rows(value, {**probe, "id": "scenario.probe"}, command_input=False):
            raise ValueError("Scenario external input is stale")
    streams = []
    for name in ("stdout_log", "stderr_log"):
        workflow.guard_path(Path(record[name]), value)
        with journal.open_regular(Path(record[name])) as handle:
            streams.append(handle.read().decode("utf-8"))
    workflow.guard_path(Path(__file__).with_name("scenario_observation.py"), value)
    if "recovery_probe" in probe:
        workflow.guard_path(Path(__file__).with_name("recovery_probe.py"), value)
    scenario = load("scenario_observation")
    status = scenario.verify_result(probe, saved["boundary"], record, stdout=streams[0], stderr=streams[1])
    expected_exit = 0 if status in {"reproduced", "observed-success"} else 1
    if finished and observed["result"]["exit_code"] != expected_exit:
        raise ValueError("Scenario worker exit does not match its observation")
    return record


def failed_dependency(contract, value, saved, result):
    """Observe an explicitly declared scenario dependency without inventing its outcome."""
    declared = value["acceptance"]["scenario_probes"][saved["repo"]]
    if not value["autonomy"].get("recovery_retries", 0) or "recovery_probe" not in declared:
        return result
    observation = load("recovery_probe").observe(str(contract), saved["repo"],
                    saved["states"][saved["repo"]]["state_path"], saved["id"], "scenario.probe", "before")
    if observation["status"] == "available":
        return result
    if observation["status"] in {"running", "uncertain"}:
        reconciliation = observation.get("reconciliation_required") is True
        return {**result, "status": observation["status"],
                "reason": observation.get("reason", "Observing scenario dependency") if reconciliation
                          else "Observing scenario dependency",
                **({"reconciliation_required": True} if reconciliation else {}),
                "dependency_observation": observation, "check_id": "scenario.probe"}
    reason = ("Declared scenario dependency is unavailable" if observation["status"] == "unavailable"
              else "Declared scenario dependency could not be verified")
    return {**result, "reason": reason, "check_id": "scenario.probe", "blocker": observation.get("operation"),
            "dependency_observation": observation}


def advance_initial(project, contract, value, deadline):
    """Observe every initial scenario before permitting any implementation.

    A request without an intent is retried only after a diagnostic is sealed
    under the dispatch lock. An uncertain or still-running worker is never retried.
    """
    operations = contract.parent / "operations"
    histories = {repo: workflow.history(contract.parent / repo, value) for repo in value["repos"]}
    if any(event[2].get("status") != "initialized" for events in histories.values() for event in events):
        paths = validate_contract_selection(value)
        for repo, events in histories.items():
            ready = next((event for _, _, event in events if event.get("status") == "ready"), None)
            if ready is None:
                continue
            workflow.validate_history(str(contract), repo)
            seals = ready.get("artifact_hashes", {})
            if all(seals.get(path) == workflow.guarded_sha(path, value) for path in paths):
                return None
        raise ValueError("No ready state seals the original scenario selection")
    completed = []
    for repo in sorted(value["acceptance"]["scenario_probes"]):
        saved = select_attempt(project, contract, value, repo, "before", deadline=deadline)
        if saved is None:
            return {"status": "blocked", "stage": "scenario-before", "repo": repo,
                    "reason": "Scenario technical retries exhausted"}
        identifier = saved["id"]
        task_path = operations / (identifier + "-scenario-task.json")
        request_path = operations / (identifier + "-worker-request.json")
        runtime.guard(contract, [operations, task_path, request_path])
        try:
            journal.publish(task_path, saved, policy_contract=str(contract))
        except FileExistsError:
            existing, _ = journal.read(task_path)
            if existing != saved:
                raise ValueError("Scenario task changed after publication")
        journal.guard_operation(str(contract), operations, identifier, project)
        observed = journal.inspect_current(operations, identifier)
        if observed.get("binding_status") == "unverified":
            return {"status": ("blocked" if observed["status"] == "uncertain" else observed["status"]), "stage": "scenario-before", "repo": repo, "phase_id": identifier,
                    "reason": observed["binding_reason"], "observation": observed}
        if observed["status"] == "absent":
            if workflow.guarded_exists(request_path, value):
                diagnostic = retirement_paths(contract, identifier)[3]
                if workflow.guarded_exists(diagnostic, value):
                    with journal.open_regular(diagnostic) as handle:
                        failed = bool(handle.read())
                    if failed:
                        retire_unstarted(project, contract, value, saved, deadline)
                        return {"status": "running", "stage": "scenario-before", "repo": repo, "phase_id": identifier}
                return {"status": "blocked", "stage": "scenario-before", "repo": repo, "phase_id": identifier,
                        "reason": "Scenario worker did not publish an intent; reconciliation is required",
                        "observation": {"status": "unavailable", "possibly_live": True},
                        "reconciliation_required": True, "next_action": "observe"}
            worker = journal.start_worker(operations, identifier, saved["argv"], project, locks=saved["locks"],
                                          policy_contract=str(contract), deadline=deadline.isoformat())
            if worker is not None:
                threading.Thread(target=worker.wait, daemon=True).start()
            return {"status": "running", "stage": "scenario-before", "repo": repo, "phase_id": identifier,
                    "worker_pid": worker.pid if worker is not None else None}
        if observed["status"] == "running" or (observed["status"] == "uncertain"
                and (observed.get("process", {}).get("status") != "exited"
                     or observed.get("process", {}).get("deadline_expired"))):
            return {"status": observed["status"], "stage": "scenario-before", "repo": repo, "phase_id": identifier}
        if observed["status"] == "finished" and observed.get("result", {}).get("exit_code") not in {0, 1}:
            return {"status": "blocked", "stage": "scenario-before", "repo": repo, "phase_id": identifier,
                    "reason": "Scenario worker did not finish with a usable observation"}
        descriptors = journal.acquire_repository_locks(saved["locks"], deadline=deadline.isoformat())
        try:
            record = validate_finished(project, contract, value, saved)
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
        if record["status"] != "reproduced":
            result = {"status": "blocked", "stage": "scenario-before", "repo": repo, "phase_id": identifier,
                      "reason": "The expected original symptom was not reproduced", "observation": record["status"],
                      "scenario_observation": record["status"]}
            return failed_dependency(contract, value, saved, result)
        completed.append(saved)
    publish_initial_selection(project, contract, value, completed, deadline)
    return None


def publish_initial_selection(project, contract, value, tasks, deadline):
    """Seal the complete set while every scenario participant is locked.

    The selection is preparatory: a lifecycle transition must validate it and
    inherit its seals before it can authorize implementation.
    """
    expected_repos = sorted(value["acceptance"]["scenario_probes"])
    if [item.get("repo") for item in tasks] != expected_repos or not tasks:
        raise ValueError("Initial scenario selection must cover every participant")
    locks = tasks[0]["locks"]
    if any(item.get("locks") != locks for item in tasks):
        raise ValueError("Scenario tasks do not lock the same participants")
    descriptors = journal.acquire_repository_locks(locks, deadline=deadline.isoformat())
    try:
        artifacts = []
        references = {}
        operations = contract.parent / "operations"
        for saved in tasks:
            record = validate_finished(project, contract, value, saved)
            if record.get("status") != "reproduced":
                raise ValueError("Initial scenario selection needs the expected symptom")
            identifier = saved["id"]
            directory = contract.parent / "scenario-observations" / saved["repo"] / identifier
            record_path = directory / "observation.json"
            paths = operation_artifacts(contract, value, identifier)
            runtime.guard(contract, [record_path])
            paths += [record_path, *(Path(path) for path in record["artifact_hashes"]),
                      *(Path(item["state_path"]) for item in saved["states"].values())]
            paths += [Path(path) for path in prior_retirements(project, contract, value, saved, deadline=deadline)]
            artifacts.extend(str(path) for path in paths)
            references[saved["repo"]] = {"phase_id": identifier, "observation_path": str(record_path),
                                          "observation_sha256": workflow.guarded_sha(record_path, value)}
        selection = {"schema_version": 1, "run_id": value["run_id"], "scenario": value["acceptance"]["original_scenario"],
                     "contract_sha256": workflow.guarded_sha(contract, value), "observations": references,
                     "artifact_hashes": workflow.seal_files(artifacts, value)}
        path = contract.parent / "scenario-observations" / "initial-selection.json"
        runtime.guard(contract, [path])
        try:
            journal.publish(path, selection, policy_contract=str(contract))
        except FileExistsError:
            existing, _ = journal.read(path)
            if existing != selection:
                raise ValueError("Initial scenario selection changed")
        return path
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def validate_initial_selection(project, contract, value, *, historical=False):
    """Validate a complete selection; the caller must seal the returned paths.

    Current validation requires participant locks. Historical validation relies
    on the caller's independent verification of the lifecycle history and seals.
    """
    path = contract.parent / "scenario-observations" / "initial-selection.json"
    runtime.guard(contract, [path])
    selection, _ = journal.read(path)
    if (not isinstance(selection, dict) or set(selection) != {"schema_version", "run_id", "scenario",
            "contract_sha256", "observations", "artifact_hashes"}
            or selection.get("schema_version") != 1 or selection.get("run_id") != value["run_id"]
            or selection.get("scenario") != value["acceptance"]["original_scenario"]
            or selection.get("contract_sha256") != workflow.guarded_sha(contract, value)):
        raise ValueError("Invalid initial scenario selection")
    references, seals = selection["observations"], selection["artifact_hashes"]
    if (not isinstance(references, dict) or set(references) != set(value["acceptance"]["scenario_probes"])
            or not isinstance(seals, dict)):
        raise ValueError("Initial scenario selection lacks participants or seals")
    workflow.check_seals(seals, value)
    operations = contract.parent / "operations"
    for repo, reference in references.items():
        if not isinstance(reference, dict) or set(reference) != {"phase_id", "observation_path", "observation_sha256"}:
            raise ValueError("Invalid selected scenario observation")
        identifier = reference["phase_id"]
        if not isinstance(identifier, str) or not re.fullmatch(r"auto-scenario-[0-9a-f]{64}(?:-retry-[1-9][0-9]*)?", identifier):
            raise ValueError("Invalid selected scenario operation")
        task_path = operations / (identifier + "-scenario-task.json")
        record_path = contract.parent / "scenario-observations" / repo / identifier / "observation.json"
        paths = [record_path, *operation_artifacts(contract, value, identifier)]
        runtime.guard(contract, [*paths])
        if (reference["observation_path"] != str(record_path)
                or reference["observation_sha256"] != seals.get(str(record_path))
                or any(str(item) not in seals for item in paths)):
            raise ValueError("Selected scenario operation is not fully sealed")
        saved, _ = journal.read(task_path)
        if (not isinstance(saved, dict) or saved.get("repo") != repo or saved.get("id") != identifier
                or saved.get("boundary") != "before" or type(saved.get("attempt")) is not int):
            raise ValueError("Selected scenario task identity changed")
        retired = prior_retirements(project, contract, value, saved, historical=historical)
        if not set(retired) <= seals.keys():
            raise ValueError("Scenario retry history is not fully sealed")
        record = validate_finished(project, contract, value, saved, historical=historical)
        if record.get("status") != "reproduced":
            raise ValueError("Selected scenario did not reproduce the expected symptom")
        required = set(record["artifact_hashes"]) | {item["state_path"] for item in saved["states"].values()}
        if not required <= seals.keys() or any(seals.get(name) != digest for name, digest in record["artifact_hashes"].items()):
            raise ValueError("Selected scenario artifacts are not fully sealed")
    return [str(path), *seals]


def validate_contract_selection(value):
    """Revalidate the original scenario selection from its frozen worker task."""
    contract = Path(value["_contract_path"])
    selection_path = contract.parent / "scenario-observations" / "initial-selection.json"
    runtime.guard(contract, [selection_path])
    selection, _ = journal.read(selection_path)
    references = selection.get("observations") if isinstance(selection, dict) else None
    if not isinstance(references, dict) or not references:
        raise ValueError("Initial scenario selection has no observations")
    first = references[sorted(references)[0]]
    identifier = first.get("phase_id") if isinstance(first, dict) else None
    if not isinstance(identifier, str) or not re.fullmatch(r"auto-scenario-[0-9a-f]{64}(?:-retry-[1-9][0-9]*)?", identifier):
        raise ValueError("Invalid initial scenario operation")
    task_path = contract.parent / "operations" / (identifier + "-scenario-task.json")
    runtime.guard(contract, [task_path])
    saved, _ = journal.read(task_path)
    cwd = saved.get("cwd") if isinstance(saved, dict) else None
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        raise ValueError("Initial scenario worker has no absolute project")
    return validate_initial_selection(Path(cwd), contract, value, historical=True)


def final_evidence(contract, value, saved, observation, *, create):
    """Record one empirical proof per applicable original scenario criterion."""
    repo, identifier = saved["repo"], saved["id"]
    directory = contract.parent / "scenario-observations" / repo / identifier
    scenario_ids = set(value["acceptance"]["criterion_ids"])
    criteria = [item for item in workflow.criteria_for(value, repo) if item["id"] in scenario_ids]
    evidence, executions = {}, []
    delivered = {item for entry in value.get("deliverables", {}).get(repo, []) for item in entry["criterion_ids"]}
    for criterion in criteria:
        criterion_id = criterion["id"]
        stem = "criterion-" + workflow.state.digest(criterion_id)
        output, execution = directory / (stem + ".json"), directory / (stem + "-execution.json")
        runtime.guard(contract, [output, execution])
        delivery = None
        if criterion_id in delivered:
            events = workflow.history(contract.parent / repo, value)
            delivery, _ = workflow.deliverable_binding(value, repo, events[-1][2].get("deliverable_manifest_path"))
            if delivery is None:
                raise ValueError("Scenario criterion lacks its required deliverable binding")
        execution_record = {"producer": "orchestrator", "command": observation["command"],
                            "exit_code": observation["exit_code"], "log": observation["stdout_log"],
                            **({"deliverable_binding": delivery} if delivery is not None else {})}
        if create:
            try:
                journal.publish(execution, execution_record, policy_contract=str(contract))
            except FileExistsError:
                pass
        existing, _ = journal.read(execution)
        if existing != execution_record:
            raise ValueError("Scenario execution evidence changed")
        dependencies = {name: observation["dependencies"][name]["after_manifest"]
                        for name in criterion["repos"] if name != repo}
        artifacts = sorted(set([str(execution), str(directory / "observation.json"),
                                *observation["artifact_hashes"], *dependencies.values(),
                                *([delivery["path"]] if delivery is not None else [])]))
        body = {"kind": "empirical", "status": "passed", "producer": "orchestrator",
                "command": observation["command"], "exit_code": observation["exit_code"],
                "environment": criterion.get("environment") or "Declared scenario environment",
                "data_scope": criterion.get("data_scope") or "Declared original scenario",
                "claims": [{"id": criterion_id, "assertion": "Declared scenario completed successfully"}],
                "scenario": value["acceptance"]["original_scenario"], "before_manifest": observation["before_manifest"],
                "after_manifest": observation["after_manifest"], "artifact_paths": artifacts,
                "execution_record": str(execution), "dependency_manifests": dependencies,
                "scenario_observation_path": str(directory / "observation.json"),
                "scenario_probe_sha256": observation["probe_sha256"], "scenario_phase_id": identifier,
                **({"deliverable_binding": delivery} if delivery is not None else {})}
        prepared = workflow.prepare_evidence_record(str(contract), repo, body)
        if create and not workflow.guarded_exists(output, value):
            workflow.record_evidence_record(str(contract), repo, body, str(output))
        actual = workflow.guarded_load(output, value)
        if actual != prepared:
            raise ValueError("Scenario criterion evidence changed")
        final = workflow.manifest(value, repo, observation["after_manifest"])
        workflow.proof(value, repo, str(output), final, criterion_id, "orchestrator")
        evidence[criterion_id] = str(output)
        executions.append(str(execution))
    return executions, evidence


def final_selection(project, contract, value, saved, *, create=False):
    """Build a source-current final selection while participant locks are held."""
    record = validate_finished(project, contract, value, saved)
    if record.get("status") != "observed-success":
        raise ValueError("Final scenario did not observe the declared success")
    executions, evidence = final_evidence(contract, value, saved, record, create=create)
    initial = validate_contract_selection(value)
    identifier = saved["id"]
    directory = contract.parent / "scenario-observations" / saved["repo"] / identifier
    operations = contract.parent / "operations"
    record_path = directory / "observation.json"
    paths = operation_artifacts(contract, value, identifier)
    runtime.guard(contract, [*paths, record_path])
    paths += [record_path, *(Path(path) for path in executions), *(Path(path) for path in evidence.values()),
              *(Path(path) for path in record["artifact_hashes"]),
              *(Path(item["state_path"]) for item in saved["states"].values()), *(Path(path) for path in initial)]
    paths += [Path(path) for path in prior_retirements(project, contract, value, saved)]
    for evidence_path in evidence.values():
        evidence_record = workflow.guarded_load(evidence_path, value)
        paths.extend(Path(path) for path in evidence_record["artifact_hashes"])
    return {"schema_version": 1, "run_id": value["run_id"], "repo": saved["repo"],
            "scenario": value["acceptance"]["original_scenario"], "probe_sha256": record["probe_sha256"],
            "initial_selection_path": initial[0], "initial_selection_sha256": workflow.guarded_sha(initial[0], value),
            "phase_id": identifier, "observation_path": str(record_path), "evidence_paths": evidence,
            "observation_sha256": workflow.guarded_sha(record_path, value),
            "artifact_hashes": workflow.seal_files([str(item) for item in paths], value)}


def advance_final(project, contract, value, repo, deadline):
    """Run the same scenario on gates-passed source before independent checking."""
    saved = select_attempt(project, contract, value, repo, "after", deadline=deadline)
    if saved is None:
        return {"status": "blocked", "stage": "scenario-after", "reason": "Scenario technical retries exhausted"}
    operations = contract.parent / "operations"
    identifier = saved["id"]
    task_path = operations / (identifier + "-scenario-task.json")
    request_path = operations / (identifier + "-worker-request.json")
    runtime.guard(contract, [operations, task_path, request_path])
    try:
        journal.publish(task_path, saved, policy_contract=str(contract))
    except FileExistsError:
        existing, _ = journal.read(task_path)
        if existing != saved:
            raise ValueError("Final scenario task changed after publication")
    journal.guard_operation(str(contract), operations, identifier, project)
    observed = journal.inspect_current(operations, identifier)
    if observed.get("binding_status") == "unverified":
        return {"status": ("blocked" if observed["status"] == "uncertain" else observed["status"]), "stage": "scenario-after", "repo": repo, "phase_id": identifier,
                "reason": observed["binding_reason"], "observation": observed}
    if observed["status"] == "absent":
        if workflow.guarded_exists(request_path, value):
            diagnostic = retirement_paths(contract, identifier)[3]
            if workflow.guarded_exists(diagnostic, value):
                with journal.open_regular(diagnostic) as handle:
                    failed = bool(handle.read())
                if failed:
                    retire_unstarted(project, contract, value, saved, deadline)
                    return {"status": "running", "stage": "scenario-after", "phase_id": identifier}
            return {"status": "blocked", "stage": "scenario-after", "phase_id": identifier,
                    "reason": "Scenario worker did not publish an intent; reconciliation is required",
                    "observation": {"status": "unavailable", "possibly_live": True},
                    "reconciliation_required": True, "next_action": "observe"}
        worker = journal.start_worker(operations, identifier, saved["argv"], project, locks=saved["locks"],
                                      policy_contract=str(contract), deadline=deadline.isoformat())
        if worker is not None:
            threading.Thread(target=worker.wait, daemon=True).start()
        return {"status": "running", "stage": "scenario-after", "phase_id": identifier,
                "worker_pid": worker.pid if worker is not None else None}
    if observed["status"] == "running" or (observed["status"] == "uncertain"
            and (observed.get("process", {}).get("status") != "exited"
                 or observed.get("process", {}).get("deadline_expired"))):
        return {"status": observed["status"], "stage": "scenario-after", "phase_id": identifier}
    if observed["status"] == "finished" and observed.get("result", {}).get("exit_code") not in {0, 1}:
        return {"status": "blocked", "stage": "scenario-after", "phase_id": identifier,
                "reason": "Scenario worker did not finish with a usable observation"}
    descriptors = journal.acquire_repository_locks(saved["locks"], deadline=deadline.isoformat())
    try:
        record = validate_finished(project, contract, value, saved)
        if record["status"] == "observed-success":
            path = contract.parent / "scenario-observations" / repo / identifier / "final-selection.json"
            runtime.guard(contract, [path])
            selection = final_selection(project, contract, value, saved, create=not workflow.guarded_exists(path, value))
            try:
                journal.publish(path, selection, policy_contract=str(contract))
            except FileExistsError:
                existing, _ = journal.read(path)
                if existing != selection:
                    raise ValueError("Final scenario selection changed")
            return None
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
    result = {"status": "blocked", "stage": "scenario-after", "repo": repo, "phase_id": identifier,
              "reason": "The final scenario did not observe the declared success", "observation": record["status"],
              "scenario_observation": record["status"]}
    return failed_dependency(contract, value, saved, result)


def validate_final_selection_current(project, contract, value, repo):
    """Revalidate the selected final probe before handing it to the checker."""
    deadline = journal.autonomous_deadline(str(contract))
    saved = select_attempt(project, contract, value, repo, "after", deadline=deadline)
    if saved is None:
        raise ValueError("Scenario technical retries exhausted")
    path = contract.parent / "scenario-observations" / repo / saved["id"] / "final-selection.json"
    runtime.guard(contract, [path])
    descriptors = journal.acquire_repository_locks(saved["locks"], deadline=deadline.isoformat() if deadline else None)
    try:
        actual, _ = journal.read(path)
        expected = final_selection(project, contract, value, saved)
        if actual != expected:
            raise ValueError("Final scenario selection changed")
        return str(path)
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def validate_final_selection_historical(value, repo, selection_path, final, previous_path, *, current=False):
    """Verify recorded evidence; current mode also rechecks source and inputs under caller-held locks."""
    contract = Path(value["_contract_path"])
    path = Path(selection_path)
    if (not path.is_absolute() or path.name != "final-selection.json"
            or path.parent.parent != contract.parent / "scenario-observations" / repo
            or not re.fullmatch(r"auto-scenario-[0-9a-f]{64}(?:-retry-[1-9][0-9]*)?", path.parent.name)):
        raise ValueError("Invalid final scenario selection path")
    runtime.guard(contract, [path])
    selection, _ = journal.read(path)
    if (not isinstance(selection, dict) or set(selection) != {"schema_version", "run_id", "repo", "scenario",
            "probe_sha256", "initial_selection_path", "initial_selection_sha256", "phase_id", "observation_path",
            "observation_sha256", "evidence_paths", "artifact_hashes"}
            or selection.get("schema_version") != 1 or selection.get("run_id") != value["run_id"]
            or selection.get("repo") != repo or selection.get("scenario") != value["acceptance"]["original_scenario"]
            or selection.get("phase_id") != path.parent.name):
        raise ValueError("Invalid final scenario selection")
    identifier = selection["phase_id"]
    operations = contract.parent / "operations"
    task_path = operations / (identifier + "-scenario-task.json")
    observation_path = path.parent / "observation.json"
    required = [observation_path, *operation_artifacts(contract, value, identifier)]
    runtime.guard(contract, required)
    seals = selection.get("artifact_hashes")
    if (not isinstance(seals, dict) or any(str(item) not in seals for item in required)
            or selection.get("observation_path") != str(observation_path)
            or selection.get("observation_sha256") != seals.get(str(observation_path))):
        raise ValueError("Final scenario operation is not fully sealed")
    workflow.check_seals(seals, value)
    saved, _ = journal.read(task_path)
    if (not isinstance(saved, dict) or saved.get("id") != identifier or saved.get("repo") != repo
            or saved.get("boundary") != "after" or type(saved.get("attempt")) is not int
            or not isinstance(saved.get("cwd"), str) or not Path(saved["cwd"]).is_absolute()):
        raise ValueError("Final scenario task identity changed")
    retired = prior_retirements(Path(saved["cwd"]), contract, value, saved, historical=True)
    if not set(retired) <= seals.keys():
        raise ValueError("Final scenario retry history is not fully sealed")
    record = validate_finished(Path(saved["cwd"]), contract, value, saved, historical=True, fresh_inputs=current)
    if current:
        for participant, reference in saved["states"].items():
            state = workflow.guarded_load(reference["state_path"], value)
            scope = sorted(set(state.get("scope", [])) | set(state.get("source_scope", [])))
            workflow.fresh(value, participant, state["source_manifest"], scope, state.get("excludes", []))
    if (record.get("status") != "observed-success" or selection.get("probe_sha256") != record.get("probe_sha256")
            or saved["states"][repo]["state_path"] != str(previous_path)
            or saved["states"][repo]["state_sha256"] != workflow.guarded_sha(previous_path, value)
            or any(seals.get(name) != digest for name, digest in record["artifact_hashes"].items())
            or any(seals.get(item["state_path"]) != item["state_sha256"] for item in saved["states"].values())):
        raise ValueError("Final scenario observation changed")
    initial = validate_contract_selection(value)
    if (selection.get("initial_selection_path") != initial[0]
            or selection.get("initial_selection_sha256") != seals.get(initial[0])
            or any(seals.get(item) != workflow.guarded_sha(item, value) for item in initial)):
        raise ValueError("Final scenario does not bind the original observation")
    evidence = selection.get("evidence_paths")
    scenario_ids = set(value["acceptance"]["criterion_ids"])
    criteria = {item["id"]: item for item in workflow.criteria_for(value, repo) if item["id"] in scenario_ids}
    if not isinstance(evidence, dict) or set(evidence) != set(criteria):
        raise ValueError("Final scenario evidence does not match its criteria")
    for criterion_id, evidence_path in evidence.items():
        expected = path.parent / ("criterion-" + workflow.state.digest(criterion_id) + ".json")
        if evidence_path != str(expected) or evidence_path not in seals:
            raise ValueError("Final scenario evidence path changed")
        item = workflow.guarded_load(evidence_path, value)
        if (item.get("scenario") != selection["scenario"] or item.get("scenario_phase_id") != identifier
                or item.get("scenario_probe_sha256") != record["probe_sha256"]
                or item.get("scenario_observation_path") != str(observation_path)
                or item.get("command") != record["command"] or item.get("exit_code") != record["exit_code"]
                or item.get("before_manifest") != record["before_manifest"]
                or item.get("after_manifest") != record["after_manifest"]
                or item.get("dependency_manifests") != {name: record["dependencies"][name]["after_manifest"]
                                                        for name in criteria[criterion_id]["repos"] if name != repo}):
            raise ValueError("Final scenario criterion evidence changed")
        workflow.proof(value, repo, evidence_path, final, criterion_id, "orchestrator", historical_seals=seals)
    return selection, [str(path), *seals]


def validate_acceptance(value, repo, assessment_path, assessment, final):
    """Require an independent checker to use the selected empirical scenario proof."""
    identifier = assessment.get("agent_checker_phase_id")
    if (assessment.get("producer") != "checker" or not isinstance(identifier, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier)):
        raise ValueError("Scenario acceptance requires an independent checker operation")
    if repo not in value["acceptance"]["scenario_probes"]:
        return []
    contract = Path(value["_contract_path"])
    task_path = contract.parent / "operations" / (identifier + "-task.json")
    runtime.guard(contract, [task_path])
    checker, _ = journal.read(task_path)
    prompt = checker.get("prompt") if isinstance(checker, dict) else None
    marker = "Inputs (JSON):\n"
    if not isinstance(prompt, str) or prompt.count(marker) != 1:
        raise ValueError("Checker lacks its scenario selection")
    try:
        inputs = json.JSONDecoder().raw_decode(prompt.split(marker, 1)[1])[0]
    except (ValueError, TypeError) as error:
        raise ValueError("Invalid checker scenario inputs") from error
    selection_path = inputs.get("SCENARIO_FINAL_SELECTION") if isinstance(inputs, dict) else None
    if not isinstance(selection_path, str):
        raise ValueError("Checker lacks its scenario selection")
    events = workflow.history(contract.parent / repo, value)
    start = workflow.guarded_load(contract.parent / "telemetry" / (identifier + "-start.json"), value)
    previous_path = start.get("previous_state_path") if isinstance(start, dict) else None
    matches = [(index, item) for index, item in enumerate(events) if str(item[1]) == previous_path]
    if (len(matches) != 1 or matches[0][1][2].get("status") != "gates-passed"
            or not (matches[0][0] == len(events) - 1 or
                    (matches[0][0] == len(events) - 2 and events[-1][2].get("status") == "verified"
                     and events[-1][2].get("assessment_path") == str(assessment_path)))):
        raise ValueError("Scenario acceptance requires the checker gates-passed predecessor")
    selection, paths = validate_final_selection_historical(value, repo, selection_path, final, matches[0][1][1], current=True)
    rows = {row.get("criterion_id"): row for row in assessment.get("criteria", []) if isinstance(row, dict)}
    for criterion_id, evidence_path in selection["evidence_paths"].items():
        if evidence_path not in rows.get(criterion_id, {}).get("evidence_paths", []):
            raise ValueError("Checker did not use the final scenario evidence")
    return paths
