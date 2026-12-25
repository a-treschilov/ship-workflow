"""Bind an acceptance assessment to its independent checker operation."""

import importlib.util
import json
from pathlib import Path
import re
from types import SimpleNamespace


def load(name):
    spec = importlib.util.spec_from_file_location("ship_assessment_proof_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agent = load("agent_operation")
response = load("agent_assessment_result")
cross = load("cross_repo_observation")


def validate(value, repo, path, assessment, previous_path, previous, final, *, access, live=True):
    identifier = assessment.get("agent_checker_phase_id")
    access.require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier),
                   "Invalid checker phase ID")
    contract = Path(value["_contract_path"])
    root = contract.parent
    output_dir = root / "assessments" / repo / identifier
    access.require(Path(path) in {output_dir / "assessment-draft.json", output_dir / "assessment.json",
                                  output_dir / "gap-assessment.json"},
                   "Checker assessment has an unexpected path")
    access.require(previous.get("status") == "gates-passed", "Checker requires a gates-passed predecessor")
    operations = root / "operations"
    start_path, end_path = (root / "telemetry" / (identifier + suffix) for suffix in ("-start.json", "-end.json"))
    start = access.guarded_load(access.absolute_file(start_path, value), value)
    end = access.guarded_load(access.absolute_file(end_path, value), value)
    identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                "phase_id": identifier, "phase": "checker"}
    access.require(isinstance(start, dict) and isinstance(end, dict)
                   and all(start.get(key) == item and end.get(key) == item for key, item in identity.items())
                   and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                   and start.get("slice_id") is None and end.get("slice_id") is None
                   and end.get("status") == "passed" and end.get("start_sha256") == access.guarded_sha(start_path, value)
                   and access.timestamp(previous["at"]) <= access.timestamp(start["at"]) <= access.timestamp(end["at"]),
                   "Checker phase binding mismatch")
    previous_hash = access.guarded_sha(previous_path, value)
    for boundary in (start, end):
        source = boundary.get("review_source")
        access.require(boundary.get("review_source_policy") == "bound"
                       and boundary.get("previous_state_path") == str(previous_path)
                       and boundary.get("previous_state_sha256") == previous_hash and isinstance(source, dict)
                       and source.get("state_sha256") == previous_hash
                       and source.get("contract_sha256") == access.guarded_sha(contract, value)
                       and isinstance(source.get("manifest"), dict), "Checker source binding mismatch")
        access.state.match_source(source["manifest"], final, access.repo_read_excludes(value, repo))
    access.require(access.timestamp(start["at"]) <= access.timestamp(start["review_source"].get("observed_at"))
                   <= access.timestamp(end["at"]) <= access.timestamp(end["review_source"].get("observed_at")),
                   "Checker source observation times are inconsistent")
    operation_paths = access.agent_operation_seals(str(contract), value, end)
    access.require(bool(operation_paths), "Checker phase lacks operation evidence")
    task_path = operations / (identifier + "-task.json")
    raw = access.guarded_load(access.absolute_file(task_path, value), value)
    access.require(isinstance(raw, dict) and isinstance(raw.get("locks"), list), "Invalid recorded checker task")
    guarded = [operations, Path("/tmp"), operations / (identifier + ".lock"),
               operations / (identifier + "-process.json"), operations / (identifier + "-process-end.json"),
               raw.get("cwd"), raw.get("role_snapshot_path"), raw.get("phase_start_path"), value["repo_paths"][repo]]
    for lock in raw["locks"]:
        access.require(isinstance(lock, dict) and isinstance(lock.get("path"), str), "Invalid checker lock")
        guarded.append(lock["path"])
    for candidate in guarded:
        access.require(isinstance(candidate, (str, Path)) and Path(candidate).is_absolute(), "Invalid checker path")
        access.guard_path(candidate, value)
    task = agent.load_task(operations, identifier, check_live_role=False)
    declaration, _ = agent.operation_journal.read(operations / (identifier + "-dispatch.json"))
    agent.validate_dispatch(task, declaration, start)
    access.require(task.get("role") == "plan-checker" and task.get("session_id") is None
                   and task.get("prompt", "").startswith(response.bound_prompt_prefix(value, repo, previous_path, previous)),
                   "Checker task lacks its independent bound source")
    amendments = load("agent_assessment_amendments").effective(value, repo, workflow=access, at=start["at"])
    if amendments:
        marker = "Inputs (JSON):\n"
        access.require(task["prompt"].count(marker) == 1, "Checker task lacks its amendment inputs")
        try:
            inputs = json.JSONDecoder().raw_decode(task["prompt"].split(marker, 1)[1])[0]
        except (ValueError, TypeError) as error:
            raise ValueError("Invalid checker amendment inputs") from error
        access.require(isinstance(inputs, dict) and inputs.get("EFFECTIVE_FIX_AMENDMENTS") == amendments
                       and all(item["sha256"] in start.get("fix_amendment_sha256s", []) for item in amendments),
                       "Checker task is not bound to the effective amendments")
        handoff = start.get("fix_checker_evidence_hashes")
        access.require(isinstance(handoff, dict) and inputs.get("CHECKER_EVIDENCE_PATHS") == sorted(handoff),
                       "Checker task does not bind the evidence handoff")
    scenario_paths = []
    if (value.get("workflow") == "fix" and value.get("acceptance", {}).get("mode") == "scenario-probe"
            and repo in value["acceptance"]["scenario_probes"]):
        marker = "Inputs (JSON):\n"
        access.require(task["prompt"].count(marker) == 1, "Checker task lacks its scenario inputs")
        try:
            inputs = json.JSONDecoder().raw_decode(task["prompt"].split(marker, 1)[1])[0]
        except (ValueError, TypeError) as error:
            raise ValueError("Invalid checker scenario inputs") from error
        selection = inputs.get("SCENARIO_FINAL_SELECTION") if isinstance(inputs, dict) else None
        access.require(isinstance(selection, str) and Path(selection).is_absolute(),
                       "Checker task lacks a final scenario selection")
        selection_path = Path(selection)
        access.require(selection_path.name == "final-selection.json"
                       and selection_path.parent.parent == root / "scenario-observations" / repo
                       and re.fullmatch(r"auto-scenario-[0-9a-f]{64}(?:-retry-[1-9][0-9]*)?", selection_path.parent.name),
                       "Checker scenario selection has an unexpected path")
        handoff = start.get("fix_checker_evidence_hashes")
        access.require(isinstance(handoff, dict) and inputs.get("CHECKER_EVIDENCE_PATHS") == sorted(handoff)
                       and handoff.get(selection) == access.guarded_sha(access.absolute_file(selection, value), value),
                       "Checker did not bind the final scenario selection")
        selected = access.guarded_load(access.absolute_file(selection, value), value)
        evidence = selected.get("evidence_paths") if isinstance(selected, dict) else None
        seals = selected.get("artifact_hashes") if isinstance(selected, dict) else None
        expected_ids = {item["id"] for item in value["criteria"] if item["id"] in value["acceptance"]["criterion_ids"]
                        and item["mandatory"] and repo in item["repos"] and item.get("assessment_repo", repo) == repo}
        access.require(isinstance(evidence, dict) and isinstance(seals, dict)
                       and set(evidence) == expected_ids and inputs.get("SCENARIO_EVIDENCE_PATHS") == evidence,
                       "Checker scenario evidence differs from its selection")
        for criterion_id, evidence_path in evidence.items():
            access.require(isinstance(criterion_id, str) and isinstance(evidence_path, str)
                           and Path(evidence_path).parent == selection_path.parent
                           and handoff.get(evidence_path) == seals.get(evidence_path)
                           and handoff.get(evidence_path) == access.guarded_sha(access.absolute_file(evidence_path, value), value),
                           "Checker did not bind scenario criterion evidence")
        scenario_paths.extend([selection, *evidence.values()])
    cross_observation = None
    cross_paths = []
    if value.get("telemetry_policy", {}).get("cross_repo_checker_binding_required"):
        marker = "CROSS_REPO_CHECKER_PHASE_START=" + str(start_path)
        access.require(task["prompt"].splitlines().count(marker) == 1,
                       "Checker task lacks its cross-repository observation")
        cross_observation = start.get("cross_repo_observation")
        access.require(cross_observation == end.get("cross_repo_observation"),
                       "Cross-repository checker boundaries differ")
        policies = SimpleNamespace(repo_read_excludes=access.repo_read_excludes)
        access.require(task["prompt"].splitlines().count(cross.read_policy_marker(value, repo, workflow=policies)) == 1,
                       "Checker task lacks its cross-repository read exclusions")
        if cross.required(value, repo):
            source = Path(__file__).resolve().parent.parent / "scripts/ship_workflow.py"
            spec = importlib.util.spec_from_file_location("ship_cross_checker_audit_workflow", source)
            cross_workflow = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cross_workflow)
            cross_paths = cross.verify(contract, value, repo, cross_observation, workflow=cross_workflow, as_of=start["at"])
        else:
            access.require(cross_observation == {"schema_version": 1, "owner": repo, "dependencies": []},
                           "Unexpected cross-repository checker observation")
    observation = agent.inspect(operations, identifier, recorded_end=end)
    access.require(observation.get("status") in {"result", "recovered-result"}, "Checker response is unavailable")
    checker = observation["agent"]
    access.require(checker.get("status") == "completed" and checker.get("session_id") == end.get("agent_id"),
                   "Checker response identity mismatch")
    access.require_independent_checker(value, checker["session_id"])
    envelope = response.decode(checker["result"])
    delivery = None
    if (value.get("telemetry_policy", {}).get("agent_deliverable_binding_required")
            and any("required_at" in entry for entry in value.get("deliverables", {}).get(repo, []))):
        manifest_path = previous.get("deliverable_manifest_path")
        manifest = access.absolute_file(manifest_path, value)
        digest = access.guarded_sha(manifest, value)
        access.require(previous.get("artifact_hashes", {}).get(str(manifest)) == digest,
                       "Checker deliverable manifest is not sealed in its predecessor")
        delivery = {"path": str(manifest), "sha256": digest}
    access.require(response.normalize(envelope, value, repo, identifier, delivery=delivery, amendments=amendments) == assessment,
                   "Assessment differs from the recorded checker response")
    if cross_observation is not None:
        for row in assessment.get("criteria", []):
            dependencies = cross.criterion_manifests(cross_observation, row.get("criterion_id"))
            if not dependencies or row.get("verification") != "verified":
                continue
            for path in row.get("evidence_paths", []):
                evidence = access.guarded_load(access.absolute_file(path, value), value)
                bound = evidence.get("dependency_manifests", {}) if isinstance(evidence, dict) else {}
                access.require(isinstance(bound, dict) and all(bound.get(name) == manifest
                               for name, manifest in dependencies.items()),
                               "Cross-repository evidence differs from the checker source observation")
    observations = []
    for entry in response.static_entries(envelope):
        for site in entry["sites"]:
            access.state.relative_path(site)
            access.require(site in final["files"], "Checker inspection site is outside the captured source")
        inspection = output_dir / ("inspection-" + entry["id"] + ".json")
        evidence_input = output_dir / ("evidence-input-" + entry["id"] + ".json")
        evidence_output = output_dir / ("evidence-" + entry["id"] + ".json")
        observation = access.guarded_load(access.absolute_file(inspection, value), value)
        prepared = access.guarded_load(access.absolute_file(evidence_input, value), value)
        evidence = access.guarded_load(access.absolute_file(evidence_output, value), value)
        expected = response.evidence_record(entry, previous["source_manifest"], output_dir, value, delivery=delivery,
            dependencies=cross.criterion_manifests(cross_observation, entry["criterion_id"])
            if cross_observation is not None else None)
        expected_observation = {"assertion": entry["assertion"], "sites": entry["sites"]}
        if expected.get("checker_operation_bound"):
            expected_observation = {**expected, "schema_version": 2, "run_id": value["run_id"],
                                    "repo": repo, "sites": entry["sites"], "observation_id": entry["id"]}
        access.require(observation == expected_observation
                       and prepared == expected and isinstance(evidence, dict)
                       and all(evidence.get(key) == item for key, item in expected.items()),
                       "Checker static observation differs from its response")
        observations.extend((str(inspection), str(evidence_input), str(evidence_output)))
    if amendments:
        static_paths = [str(output_dir / ("evidence-" + entry["id"] + ".json"))
                        for entry in response.static_entries(envelope)]
        load("agent_assessment_amendments").verify_evidence_handoff(
            assessment, start, static_paths, value, workflow=access)
    prior_paths = []
    prefix = "auto-checker-" + previous_hash
    retry_id = re.fullmatch(re.escape(prefix) + r"-retry-([1-9][0-9]*)", identifier)
    if retry_id:
        count = int(retry_id.group(1))
        access.require(count <= value.get("autonomy", {}).get("technical_retries", 0),
                       "Checker retry budget exceeded")
        retry = load("agent_preintent_retry")
        for number in range(count):
            prior = prefix if number == 0 else prefix + "-retry-" + str(number)
            paths = retry.paths(contract, prior)
            access.guard_path(paths[0], value)
            with agent.operation_journal.open_directory(operations) as directory:
                exists = agent.operation_journal.exists_at(directory, paths[0].name)
            if exists:
                prior_paths.extend(retry.validate(contract, value, repo, prior, previous_hash, workflow=access,
                                                  journal=agent.operation_journal, agent=agent, live=live))
    return [str(start_path), str(end_path), *operation_paths, *observations, *cross_paths, *prior_paths, *scenario_paths]
