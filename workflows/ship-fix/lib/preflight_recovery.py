"""Bind a separately budgeted preflight recheck to a recorded failed attempt or retired launch."""

from pathlib import Path
import importlib.util
import json


spec = importlib.util.spec_from_file_location("ship_preflight_recovery_check_paths", Path(__file__).with_name("check_paths.py"))
check_paths = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_paths)
spec = importlib.util.spec_from_file_location("ship_preflight_recovery_preintent", Path(__file__).with_name("preflight_preintent_retry.py"))
preintent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preintent)


def identifier(state_hash, attempt):
    if not isinstance(state_hash, str) or len(state_hash) != 64 or any(c not in "0123456789abcdef" for c in state_hash):
        raise ValueError("Invalid preflight state hash")
    if type(attempt) is not int or attempt < 0:
        raise ValueError("Invalid preflight attempt")
    base = "auto-preflight-" + state_hash
    return base if attempt == 0 else base + "-retry-" + str(attempt)


def marker_path(contract, state_hash, number):
    if type(number) is not int or number < 1:
        raise ValueError("Invalid preflight recovery number")
    return Path(contract).parent / "operations" / (identifier(state_hash, 0) + "-recovery-" + str(number) + ".json")


def failure_artifacts(contract, value, repo, state_path, state_hash, attempt, *, workflow, journal, live=True):
    """Revalidate one failed probe or retired launch and return its sealed files."""
    prior = identifier(state_hash, attempt)
    operations = contract.parent / "operations"
    retirement, *_ = preintent.paths(contract, prior)
    workflow.guard_path(retirement, value)
    if workflow.guarded_exists(retirement, value):
        marker = workflow.guarded_load(retirement, value)
        verify_live = live and isinstance(marker, dict) and "worker_lock_sha256" in marker
        paths = [Path(path) for path in preintent.validate(contract, value, repo, prior, state_hash,
                                                            workflow=workflow, journal=journal, live=verify_live)]
        return "preintent", paths
    paths = [operations / (prior + "-gate-task.json"), contract.parent / "telemetry" / (prior + "-start.json"),
             contract.parent / "telemetry" / (prior + "-end.json"), operations / (prior + "-intent.json"),
             operations / (prior + "-result.json"), operations / (prior + "-stdout"), operations / (prior + "-stderr")]
    paths += [operations / (prior + "-process.json"), operations / (prior + "-process-end.json")]
    for index, path in enumerate(paths):
        workflow.guard_path(path, value)
        if index != 4 and not workflow.guarded_exists(path, value):
            raise ValueError("Preflight recovery requires a completed failed operation")
    task, _ = journal.read(paths[0])
    start, start_hash = journal.read(paths[1])
    end, _ = journal.read(paths[2])
    if (not isinstance(task, dict) or task.get("schema_version") != 1 or task.get("id") != prior
            or task.get("state_path") != str(state_path)
            or task.get("state_sha256") != state_hash or task.get("contract_path") != str(contract)
            or task.get("contract_sha256") != workflow.guarded_sha(contract, value)
            or not isinstance(start, dict) or not isinstance(end, dict)
            or start.get("event") != "phase-start" or end.get("event") != "phase-end"
            or start.get("phase_id") != prior or end.get("phase_id") != prior
            or start.get("phase") != "preflight" or end.get("phase") != "preflight"
            or start.get("repo") != repo or end.get("repo") != repo
            or start.get("run_id") != value["run_id"] or end.get("run_id") != value["run_id"]
            or start.get("workflow") != value["workflow"] or end.get("workflow") != value["workflow"]
            or end.get("start_sha256") != start_hash or end.get("status") != "failed"):
        raise ValueError("Preflight recovery does not bind a failed check")
    preintent.guard_inspection(contract, value, prior, workflow=workflow)
    if live:
        observation = journal.inspect(operations, prior)
    else:
        with journal.open_directory(operations) as parent:
            observation = journal._inspect_at(parent, prior)
    observed_intent = observation.get("intent")
    has_identity = isinstance(observed_intent, dict) and "worker_lock_sha256" in observed_intent
    if has_identity:
        launch_path = operations / (prior + "-worker-request.json")
        workflow.guard_path(launch_path, value)
        launch = workflow.guarded_load(launch_path, value)
        if not isinstance(launch, dict) or launch.get("worker_lock_sha256") != observed_intent["worker_lock_sha256"]:
            raise ValueError("Preflight recovery intent does not bind its worker launch")
        expected = {"schema_version": 1, "id": prior, "argv": task.get("argv"), "cwd": task.get("cwd"),
                    "stdin_sha256": None, "locks": task.get("locks"), "policy_contract": str(contract)}
        if not journal.worker_launch_matches(launch, expected, launch_path, inherited_policy=value.get("_read_policy", ()),
                                             expected_sha256=value.get("_expected_contract_sha256"), live=live):
            raise ValueError("Preflight recovery worker launch binding changed")
        for suffix in ("-worker-binding.json", "-worker-lock.json"):
            artifact = operations / (prior + suffix)
            workflow.guard_path(artifact, value)
            paths.append(artifact)
        paths.append(launch_path)
        if live:
            observation = journal.inspect_current(operations, prior)
    if observation.get("binding_status") == "unverified":
        raise ValueError("Preflight recovery worker requires reconciliation")
    finished = observation.get("status") == "finished" and observation.get("result", {}).get("exit_code") == 1
    exited = observation.get("status") == "uncertain" and observation.get("process", {}).get("status") == "exited"
    if not finished and not exited:
        raise ValueError("Preflight recovery requires a completed failed operation")
    intent = observation.get("intent")
    if (not isinstance(intent, dict) or intent.get("argv") != task.get("argv")
            or intent.get("cwd") != task.get("cwd") or intent.get("locks") != task.get("locks")
            or intent.get("stdin_sha256") is not None or intent.get("policy_contract") != str(contract)):
        raise ValueError("Preflight recovery operation differs from its task")
    process, process_hash = journal.read(paths[7])
    process_end, _ = journal.read(paths[8])
    if (not isinstance(process, dict) or not isinstance(process_end, dict)
            or process.get("schema_version") != 1 or process_end.get("schema_version") != 1
            or process.get("id") != prior or process_end.get("id") != prior
            or process.get("intent_sha256") != (observation["result"].get("intent_sha256") if finished
                                                 else observation.get("intent_sha256"))
            or type(process.get("group")) is not int or process["group"] <= 0
            or process_end.get("group") != process["group"] or process_end.get("start_sha256") != process_hash
            or any(process_end.get(key) != workflow.guarded_sha(path, value)
                   for key, path in (("stdout_sha256", paths[5]), ("stderr_sha256", paths[6])))):
        raise ValueError("Preflight recovery process evidence changed")
    with journal.open_regular(paths[5]) as handle:
        summary = json.load(handle)
    if (not isinstance(summary, dict) or summary.get("command") != "checks"
            or summary.get("status") != "failed" or summary.get("exit_code") != 1):
        raise ValueError("Preflight recovery requires an actual failed check")
    repos = summary.get("repos")
    entry = repos.get(repo) if isinstance(repos, dict) and set(repos) == {repo} else None
    checks = (entry.get("checks") if isinstance(entry, dict) and entry.get("repo") == repo
              and entry.get("group") == "preflight_checks" else None)
    declared = {item["id"] for item in value["preflight_checks"][repo]}
    declared.update(item["id"] for item in value.get("prerequisites", [])
                    if item.get("repo") == repo and item.get("autonomous_check") is True
                    and not item.get("evidence_paths"))
    if not isinstance(checks, dict) or set(checks) != declared:
        raise ValueError("Preflight recovery check summary differs from its contract")
    failed = [key for key, item in checks.items() if isinstance(item, dict) and item.get("status") == "failed"]
    if not failed:
        raise ValueError("Preflight recovery has no recorded failed check")
    output = contract.parent / "preflight" / repo / prior
    for key in failed:
        item = checks[key]
        if item.get("selected") is not True or type(item.get("exit_code")) is not int or item["exit_code"] == 0:
            raise ValueError("Invalid failed preflight check")
        for field, suffix in (("log", ".log"), ("evidence", "-record.json")):
            reference = item.get(field)
            path = check_paths.artifact(output, key, suffix)
            workflow.guard_path(path, value)
            if (not isinstance(reference, dict) or reference.get("path") != str(path)
                    or not workflow.guarded_exists(path, value)
                    or workflow.guarded_sha(path, value) != reference.get("sha256")):
                raise ValueError("Failed preflight check evidence changed")
            paths.append(path)
    if not finished:
        paths.pop(4)
    return "failed-check", paths


def decision(contract, value, repo, state_path, state_hash, number, reason, *, workflow, journal, live=True):
    """Capture a failed check or retired launch and never certify the correction."""
    contract, state_path = Path(contract), Path(state_path)
    policy = value.get("autonomy", {})
    technical = policy.get("technical_retries", 0)
    limit = policy.get("preflight_recovery_retries", 0)
    if (type(technical) is not int or technical < 0 or type(limit) is not int or limit < 0
            or type(number) is not int or not 1 <= number <= limit):
        raise ValueError("Preflight recovery budget exhausted")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 4000:
        raise ValueError("Preflight recovery requires a reason")
    if repo not in value["repos"] or state_path.parent != contract.parent / repo:
        raise ValueError("Preflight recovery state is outside its repository")
    workflow.guard_path(state_path, value)
    state, actual_state_hash = journal.read(state_path)
    if actual_state_hash != state_hash or not isinstance(state, dict) or state.get("status") != "initialized":
        raise ValueError("Preflight recovery state changed")
    prior = identifier(state_hash, technical + number - 1)
    failure_kind, paths = failure_artifacts(contract, value, repo, state_path, state_hash,
                                            technical + number - 1, workflow=workflow, journal=journal, live=live)
    if number == 1:
        for attempt in range(technical):
            _, previous_paths = failure_artifacts(contract, value, repo, state_path, state_hash, attempt,
                                                  workflow=workflow, journal=journal, live=live)
            paths.extend(previous_paths)
    else:
        previous = marker_path(contract, state_hash, number - 1)
        workflow.guard_path(previous, value)
        if not workflow.guarded_exists(previous, value):
            raise ValueError("Preflight recovery history has a gap")
        paths.append(previous)
    return {"schema_version": 1, "run_id": value["run_id"], "repo": repo,
            "contract_sha256": workflow.guarded_sha(contract, value), "state_path": str(state_path),
            "state_sha256": state_hash, "recovery": number, "prior_phase": prior,
            "failure_kind": failure_kind, "reason": reason,
            "artifact_hashes": {str(path): workflow.guarded_sha(path, value) for path in paths}}


def validate(contract, value, repo, state_path, state_hash, number, *, workflow, journal):
    paths = []
    for current in range(1, number + 1):
        path = marker_path(contract, state_hash, current)
        workflow.guard_path(path, value)
        actual, _ = journal.read(path)
        if not isinstance(actual, dict):
            raise ValueError("Invalid preflight recovery")
        expected = decision(contract, value, repo, state_path, state_hash, current, actual.get("reason"),
                            workflow=workflow, journal=journal, live=False)
        if actual != expected:
            raise ValueError("Preflight recovery evidence changed")
        paths.extend([str(path), *actual["artifact_hashes"]])
    return list(dict.fromkeys(paths))
