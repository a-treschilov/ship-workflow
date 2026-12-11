"""Materialize an identified read-only checker's returned assessment."""

import importlib.util
import os
from pathlib import Path


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HERE = Path(__file__).resolve().parent
agent = load("ship_assessment_agent", HERE / "agent_operation.py")
response = load("ship_assessment_response", HERE / "agent_assessment_result.py")
cross = load("ship_assessment_cross_repo", HERE / "cross_repo_observation.py")
amendment_context = load("ship_assessment_amendments", HERE / "agent_assessment_amendments.py")
review = load("ship_assessment_review", HERE / "agent_review.py")
workflow = review.workflow
journal = agent.operation_journal


def materialize(contract_path, phase_id):
    """Validate the actual response and evidence before publishing an assessment."""
    journal.validate_identifier(phase_id)
    contract = Path(contract_path)
    if not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Checker materialization requires an absolute contract.json path")
    root = contract.parent
    operations = root / "operations"
    start_path = root / "telemetry" / (phase_id + "-start.json")
    end_path = root / "telemetry" / (phase_id + "-end.json")
    agent.runtime_access.guard(contract, [operations, start_path, end_path])
    value = workflow.contract(str(contract))
    start, start_hash = journal.read(start_path)
    end, _ = journal.read(end_path)
    if (not isinstance(start, dict) or not isinstance(end, dict) or start.get("event") != "phase-start"
            or end.get("event") != "phase-end" or start.get("phase") != "checker" or end.get("phase") != "checker"
            or start.get("phase_id") != phase_id or end.get("phase_id") != phase_id or end.get("status") != "passed"
            or end.get("start_sha256") != start_hash or start.get("repo") not in value["repos"]
            or any(start.get(key) != end.get(key) for key in ("run_id", "workflow", "repo", "slice_id", "phase_id"))
            or start.get("run_id") != value["run_id"] or start.get("workflow") != value["workflow"]
            or start.get("slice_id") is not None or start.get("review_source_policy") != "bound"
            or end.get("review_source_policy") != "bound"):
        raise ValueError("Checker phase boundaries are invalid")
    if not workflow.agent_operation_seals(str(contract), value, end):
        raise ValueError("Checker phase lacks operation evidence")
    task = agent.load_task(operations, phase_id, check_live_role=False)
    declared, _ = journal.read(operations / (phase_id + "-dispatch.json"))
    agent.validate_dispatch(task, declared, start)
    observed = agent.inspect(operations, phase_id, recorded_end=end)
    if observed.get("status") not in {"result", "recovered-result"}:
        raise ValueError("Checker response is unavailable")
    checker = observed["agent"]
    if checker.get("status") != "completed" or checker.get("session_id") != end.get("agent_id"):
        raise ValueError("Checker response identity differs from its phase")
    workflow.require_independent_checker(value, checker["session_id"])
    repo = start["repo"]
    events = workflow.history(root / repo, value)
    if not events or events[-1][2].get("status") != "gates-passed":
        raise ValueError("Checker requires the current gates-passed state")
    previous_path, previous = events[-1][1:]
    previous_hash = workflow.guarded_sha(previous_path, value)
    if not task["prompt"].startswith(response.bound_prompt_prefix(value, repo, previous_path, previous)):
        raise ValueError("Checker task lacks its bound source inputs")
    if value.get("telemetry_policy", {}).get("cross_repo_checker_binding_required"):
        marker = "CROSS_REPO_CHECKER_PHASE_START=" + str(start_path)
        if task["prompt"].splitlines().count(marker) != 1:
            raise ValueError("Checker task lacks its cross-repository observation")
        if task["prompt"].splitlines().count(cross.read_policy_marker(value, repo, workflow=workflow)) != 1:
            raise ValueError("Checker task lacks its cross-repository read exclusions")
    if not workflow.timestamp(previous["at"]) <= workflow.timestamp(start["at"]) <= workflow.timestamp(end["at"]):
        raise ValueError("Checker phase predates the current source")
    scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
    final = workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
    for boundary in (start, end):
        source = boundary.get("review_source")
        if (boundary.get("previous_state_path") != str(previous_path)
                or boundary.get("previous_state_sha256") != previous_hash or not isinstance(source, dict)
                or source.get("state_sha256") != previous_hash
                or source.get("contract_sha256") != workflow.guarded_sha(contract, value)
                or not isinstance(source.get("manifest"), dict)):
            raise ValueError("Checker phase does not bind the current source")
        workflow.state.match_source(source["manifest"], final, workflow.repo_read_excludes(value, repo))
    envelope = response.decode(checker["result"])
    delivery = None
    if value.get("telemetry_policy", {}).get("agent_deliverable_binding_required"):
        delivery, _ = workflow.deliverable_binding(value, repo, previous.get("deliverable_manifest_path"))
    amendments = amendment_context.effective(value, repo, workflow=workflow, at=start["at"])
    assessment = response.normalize(envelope, value, repo, phase_id, delivery=delivery, amendments=amendments)
    output_dir = root / "assessments" / repo / phase_id
    draft, output, gap_output = (output_dir / name for name in ("assessment-draft.json", "assessment.json", "gap-assessment.json"))
    agent.runtime_access.guard(contract, [output_dir, draft, output, gap_output])
    with workflow.state.open_directory(output_dir, create=True):
        pass
    locks = agent.phase_locks(contract, value, {"repo": repo, "phase": "checker"}, "plan-checker")
    descriptors = journal.acquire_repository_locks(locks)
    try:
        latest = workflow.history(root / repo, value)
        if not latest or latest[-1][1] != previous_path or workflow.guarded_sha(previous_path, value) != previous_hash:
            raise ValueError("Checker state changed before materialization")
        workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
        cross_observation = None
        if value.get("telemetry_policy", {}).get("cross_repo_checker_binding_required"):
            cross_observation = start.get("cross_repo_observation")
            workflow.require(cross_observation == end.get("cross_repo_observation"),
                             "Cross-repository checker boundaries differ")
            cross.verify(contract, value, repo, cross_observation, workflow=workflow, current=True, as_of=start["at"])
        for entry in response.static_entries(envelope):
            criterion = workflow.spec(value, repo, entry["criterion_id"])
            if criterion.get("kind") != "static":
                raise ValueError("Checker inspection cannot replace empirical evidence")
            for site in entry["sites"]:
                workflow.state.relative_path(site)
                if site not in final["files"]:
                    raise ValueError("Checker inspection site is outside the captured source")
            inspection = output_dir / ("inspection-" + entry["id"] + ".json")
            evidence_input = output_dir / ("evidence-input-" + entry["id"] + ".json")
            evidence_output = output_dir / ("evidence-" + entry["id"] + ".json")
            agent.runtime_access.guard(contract, [inspection, evidence_input, evidence_output, Path(task["cwd"]) / review.HELPER])
            evidence_record = response.evidence_record(entry, previous["source_manifest"], output_dir,
                value, delivery=delivery, dependencies=cross.criterion_manifests(cross_observation, entry["criterion_id"])
                if cross_observation is not None else None)
            inspection_record = {"assertion": entry["assertion"], "sites": entry["sites"]}
            if evidence_record.get("checker_operation_bound"):
                inspection_record = {**evidence_record, "schema_version": 2, "run_id": value["run_id"],
                                     "repo": repo, "sites": entry["sites"], "observation_id": entry["id"]}
            review.publish_once(inspection, inspection_record)
            review.publish_once(evidence_input, evidence_record)
            review.record_evidence(Path(task["cwd"]), contract, repo, evidence_input, evidence_output)
        review.publish_once(draft, assessment)
        required_ids = {item["id"] for item in workflow.criteria_for(value, repo)}
        allowed_ids = {item["id"] for item in value["criteria"] if repo in item["repos"]}
        gaps = response.gaps(assessment, required_ids, allowed_ids)
        if gaps:
            workflow.agent_assessment_proof(value, repo, str(draft), assessment, final)
            workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
            review.publish_once(gap_output, assessment)
            return {"status": "needs-fix", "assessment_path": str(gap_output), "phase_id": phase_id,
                    "criterion_ids": gaps}
        initial = workflow.manifest(value, repo, previous["initial_manifest"])
        delivery, _ = workflow.deliverable_binding(value, repo, previous.get("deliverable_manifest_path"))
        workflow.assessment(value, repo, str(draft), final, initial, delivery=delivery)
        workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
        review.publish_once(output, assessment)
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
    return {"status": "verified", "assessment_path": str(output), "phase_id": phase_id}
