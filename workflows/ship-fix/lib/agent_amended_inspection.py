"""Verify an added static requirement against a recorded checker operation."""

import importlib.util
import json
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_amended_inspection_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verify(value, repo, inspection, criterion, amendment, start, end, source, *, access):
    root = Path(value["_contract_path"]).parent
    identifier = inspection["checker_phase_id"]
    operations = root / "operations"
    task = load("agent_operation").load_task(operations, identifier, check_live_role=False)
    agent = load("agent_operation")
    declaration, _ = agent.operation_journal.read(operations / (identifier + "-dispatch.json"))
    agent.validate_dispatch(task, declaration, start)
    access.require(task.get("role") == "plan-checker" and task.get("session_id") is None,
                   "Amended inspection needs an independent checker task")
    previous = access.guarded_load(access.absolute_file(start["previous_state_path"], value), value)
    prefix = load("agent_assessment_result").bound_prompt_prefix(value, repo, start["previous_state_path"], previous)
    access.require(task.get("prompt", "").startswith(prefix), "Amended inspection checker source differs")
    marker = "Inputs (JSON):\n"
    access.require(task["prompt"].count(marker) == 1, "Amended checker input is missing")
    try:
        inputs = json.JSONDecoder().raw_decode(task["prompt"].split(marker, 1)[1])[0]
    except (TypeError, ValueError) as error:
        raise ValueError("Invalid amended checker input") from error
    context = load("agent_assessment_amendments").effective(value, repo, workflow=access, at=start["at"])
    access.require(isinstance(inputs, dict) and inputs.get("EFFECTIVE_FIX_AMENDMENTS") == context
                   and any(item["sha256"] == amendment["sha256"] and criterion["id"] in item["criterion_ids"]
                           for item in context), "Checker did not receive the effective amendment")
    for boundary in (start, end):
        observed_source = boundary.get("review_source")
        access.require(boundary.get("review_source_policy") == "bound" and isinstance(observed_source, dict)
                       and boundary.get("previous_state_path") == start["fix_checker_state"]["path"]
                       and boundary.get("previous_state_sha256") == start["fix_checker_state"]["sha256"]
                       and observed_source.get("contract_sha256") == access.guarded_sha(value["_contract_path"], value)
                       and observed_source.get("state_sha256") == start["fix_checker_state"]["sha256"],
                       "Amended checker source is not bound")
        access.state.match_source(observed_source["manifest"], source, access.repo_read_excludes(value, repo))
    sealed = access.agent_operation_seals(value["_contract_path"], value, end)
    access.require(bool(sealed), "Amended checker lacks operation evidence")
    observed = agent.inspect(operations, identifier, recorded_end=end)
    checker = observed.get("agent") if isinstance(observed, dict) else None
    access.require(observed.get("status") in {"result", "recovered-result"} and isinstance(checker, dict)
                   and checker.get("status") == "completed" and checker.get("session_id") == end.get("agent_id"),
                   "Amended checker response is unavailable")
    entries = load("agent_assessment_result").static_entries(load("agent_assessment_result").decode(checker["result"]))
    matches = [entry for entry in entries if entry.get("id") == inspection.get("observation_id")]
    access.require(len(matches) == 1 and matches[0].get("criterion_id") == criterion["id"]
                   and all(matches[0].get(key) == inspection.get(key)
                           for key in ("assertion", "sites", "environment", "data_scope")),
                   "Amended inspection differs from the checker response")
    expected_path = str(root / "assessments" / repo / identifier / ("inspection-" + matches[0]["id"] + ".json"))
    expected_artifacts = [expected_path]
    dependencies = inspection.get("dependency_manifests", {})
    access.require(isinstance(dependencies, dict), "Invalid amended inspection dependencies")
    expected_artifacts.extend(dependencies.values())
    delivery = inspection.get("deliverable_binding")
    if delivery is not None:
        access.require(isinstance(delivery, dict) and isinstance(delivery.get("path"), str),
                       "Invalid amended inspection deliverable")
        expected_artifacts.append(delivery["path"])
    access.require(inspection.get("checker_inspection_path") == expected_path
                   and inspection.get("artifact_paths") == expected_artifacts
                   and inspection.get("claims") == [{"id": criterion["id"], "assertion": matches[0]["assertion"]}],
                   "Amended inspection claim differs from the checker response")
    return sealed
