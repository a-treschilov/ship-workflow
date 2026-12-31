"""Bind an updated matrix to a source-bound read-only author response."""

import importlib.util
import json
from pathlib import Path
import re


def load(name):
    spec = importlib.util.spec_from_file_location("ship_matrix_proof_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agent = load("agent_operation")
response = load("agent_matrix_refresh_response")
retry = load("matrix_refresh_retry")


def context(contract, value, repo, previous_path, previous, base_path, base, *, workflow):
    identifiers = response.missing(value, repo, base)
    criteria = [criterion for criterion in value["criteria"] if criterion["id"] in identifiers]
    return {"contract_path": str(contract), "repo": repo, "repo_path": value["repo_paths"][repo],
            "state_path": str(previous_path), "state_sha256": workflow.guarded_sha(previous_path, value),
            "source_manifest": previous["source_manifest"], "matrix_path": str(base_path),
            "matrix_sha256": workflow.guarded_sha(base_path, value),
            "amendment_sha256s": [item["sha256"] for item in value.get("_fix_amendments", [])],
            "missing_criteria": criteria, "read_excludes": workflow.repo_read_excludes(value, repo)}


def validate(contract, value, repo, previous_path, previous, matrix_path, identifier, final, *, workflow, event_at=None, live=True):
    """Validate exact source, approved additions, agent dispatch and resulting matrix."""
    workflow.require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier),
                     "Invalid matrix refresh phase ID")
    contract, root = Path(contract), Path(contract).parent
    operations = root / "operations"
    output = root / repo / "matrix-refresh" / identifier / "matrix.json"
    workflow.require(str(matrix_path) == str(output) and previous.get("status") in {"implemented", "edited-unverified"},
                     "Invalid matrix refresh output or predecessor")
    base_path = workflow.absolute_file(previous.get("matrix_path"), value)
    base = workflow.guarded_load(base_path, value)
    workflow.require(previous.get("artifact_hashes", {}).get(str(base_path)) == workflow.guarded_sha(base_path, value),
                     "Matrix refresh base is not sealed by its predecessor")
    start_path = root / "telemetry" / (identifier + "-start.json")
    end_path = root / "telemetry" / (identifier + "-end.json")
    start, end = (workflow.guarded_load(workflow.absolute_file(path, value), value) for path in (start_path, end_path))
    identity = {"run_id": value["run_id"], "workflow": "fix", "repo": repo,
                "phase_id": identifier, "phase": "matrix-refresh"}
    workflow.require(isinstance(start, dict) and isinstance(end, dict)
                     and all(start.get(k) == v and end.get(k) == v for k, v in identity.items())
                     and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                     and end.get("status") == "passed" and end.get("start_sha256") == workflow.guarded_sha(start_path, value)
                     and workflow.timestamp(previous["at"]) <= workflow.timestamp(start["at"]) <= workflow.timestamp(end["at"]),
                     "Matrix refresh phase binding mismatch")
    if event_at is not None:
        workflow.require(workflow.timestamp(end["at"]) <= workflow.timestamp(event_at),
                         "Matrix refresh ended after the transition")
    expected = context(contract, value, repo, previous_path, previous, base_path, base, workflow=workflow)
    workflow.require(expected["missing_criteria"] and start.get("fix_amendment_sha256s") == expected["amendment_sha256s"],
                     "Matrix refresh amendments differ from the source state")
    prefix = "auto-matrix-refresh-" + workflow.state.digest(expected)
    match = re.fullmatch(re.escape(prefix) + r"-retry-([1-9][0-9]*)", identifier)
    workflow.require(identifier == prefix or match is not None, "Matrix refresh phase differs from its input")
    count = int(match.group(1)) if match else 0
    workflow.require(count <= value.get("autonomy", {}).get("technical_retries", 0),
                     "Matrix refresh retry limit exceeded")
    prior_paths = []
    for number in range(count):
        prior_id = prefix if number == 0 else prefix + "-retry-" + str(number)
        marker, _, prior_task_path, prior_start_path, _ = retry.paths(contract, prior_id)
        workflow.guard_path(marker, value)
        if workflow.guarded_exists(marker, value):
            prior_paths += retry.validate(contract, value, prior_id, expected["state_sha256"], workflow=workflow,
                                          journal=agent.operation_journal, agent=agent, live=live)
            prior_start = workflow.guarded_load(workflow.absolute_file(prior_start_path, value), value)
            prior_task = agent.load_task(operations, prior_id, check_live_role=False)
            prior_declaration, _ = agent.operation_journal.read(operations / (prior_id + "-dispatch.json"))
            agent.validate_dispatch(prior_task, prior_declaration, prior_start)
            workflow.require(prior_start.get("phase") == "matrix-refresh"
                             and prior_start.get("repo") == repo and prior_start.get("phase_id") == prior_id
                             and prior_start.get("previous_state_sha256") == expected["state_sha256"]
                             and prior_start.get("fix_amendment_sha256s") == expected["amendment_sha256s"]
                             and prior_task.get("role") == "implementer"
                             and prior_task.get("prompt") in response.accepted_prompts(expected),
                             "Prior failed matrix worker differs from its approved input")
            continue
        prior_end_path = root / "telemetry" / (prior_id + "-end.json")
        prior_start = workflow.guarded_load(workflow.absolute_file(prior_start_path, value), value)
        prior_end = workflow.guarded_load(workflow.absolute_file(prior_end_path, value), value)
        workflow.require(prior_start.get("phase") == prior_end.get("phase") == "matrix-refresh"
                         and prior_start.get("phase_id") == prior_end.get("phase_id") == prior_id
                         and prior_start.get("repo") == prior_end.get("repo") == repo
                         and prior_end.get("start_sha256") == workflow.guarded_sha(prior_start_path, value)
                         and prior_start.get("previous_state_sha256") == expected["state_sha256"]
                         and prior_start.get("fix_amendment_sha256s") == expected["amendment_sha256s"]
                         and prior_end.get("status") in {"passed", "failed", "blocked", "interrupted"},
                         "Invalid prior matrix refresh boundary")
        sealed = workflow.agent_operation_seals(str(contract), value, prior_end)
        workflow.require(bool(sealed), "Prior matrix refresh operation evidence is missing")
        prior_task = agent.load_task(operations, prior_id, check_live_role=False)
        declaration, _ = agent.operation_journal.read(operations / (prior_id + "-dispatch.json"))
        agent.validate_dispatch(prior_task, declaration, prior_start)
        workflow.require(prior_task.get("role") == "implementer" and prior_task.get("prompt") in response.accepted_prompts(expected),
                         "Prior matrix refresh task differs from its approved input")
        observation = agent.inspect(operations, prior_id, recorded_end=prior_end)
        actual = observation.get("agent")
        text = actual.get("result") if isinstance(actual, dict) else None
        try:
            raw = json.loads(text)
        except (TypeError, ValueError):
            raw = None
        workflow.require(not (isinstance(raw, dict) and set(raw) == {"status", "reason"}
                              and raw.get("status") == "blocked" and isinstance(raw.get("reason"), str)
                              and raw["reason"].strip()), "Explicit matrix blocker cannot be retried")
        try:
            response.decode(text, {item["id"] for item in expected["missing_criteria"]})
            valid_reply = True
        except (TypeError, ValueError):
            valid_reply = False
        workflow.require(prior_end["status"] != "passed" or not valid_reply,
                         "Successful matrix refresh cannot be retried")
        prior_paths += [str(prior_start_path), str(prior_end_path), *sealed]
    for boundary in (start, end):
        observed = boundary.get("review_source")
        workflow.require(boundary.get("review_source_policy") == "bound"
                         and boundary.get("previous_state_path") == str(previous_path)
                         and boundary.get("previous_state_sha256") == expected["state_sha256"]
                         and isinstance(observed, dict) and observed.get("state_sha256") == expected["state_sha256"]
                         and observed.get("contract_sha256") == workflow.guarded_sha(contract, value)
                         and isinstance(observed.get("manifest"), dict), "Matrix refresh source binding mismatch")
        workflow.state.match_source(observed["manifest"], final, workflow.repo_read_excludes(value, repo))
    paths = workflow.agent_operation_seals(str(contract), value, end)
    workflow.require(bool(paths), "Matrix refresh operation evidence is missing")
    task_path = operations / (identifier + "-task.json")
    task = workflow.guarded_load(workflow.absolute_file(task_path, value), value)
    workflow.require(isinstance(task, dict) and isinstance(task.get("locks"), list), "Invalid matrix refresh task")
    for path in [operations, Path("/tmp"), task.get("cwd"), task.get("role_snapshot_path"),
                 task.get("phase_start_path"), *[lock.get("path") for lock in task["locks"] if isinstance(lock, dict)]]:
        workflow.require(isinstance(path, (str, Path)) and Path(path).is_absolute(), "Invalid matrix refresh path")
        workflow.guard_path(path, value)
    task = agent.load_task(operations, identifier, check_live_role=False)
    declaration, _ = agent.operation_journal.read(operations / (identifier + "-dispatch.json"))
    agent.validate_dispatch(task, declaration, start)
    workflow.require(task.get("role") == "implementer" and task.get("prompt") in response.accepted_prompts(expected),
                     "Matrix refresh task differs from its approved input")
    observation = agent.inspect(operations, identifier, recorded_end=end)
    actual = observation.get("agent")
    workflow.require(observation.get("status") in {"result", "recovered-result"} and isinstance(actual, dict)
                     and actual.get("status") == "completed" and actual.get("session_id") == end.get("agent_id"),
                     "Matrix refresh response is unavailable")
    rows = response.decode(actual.get("result"), {item["id"] for item in expected["missing_criteria"]})
    workflow.require(workflow.guarded_load(workflow.absolute_file(output, value), value) == response.extend(base, rows),
                     "Matrix differs from the author's bound response")
    return [str(start_path), str(end_path), str(base_path), str(output), *paths, *prior_paths]
