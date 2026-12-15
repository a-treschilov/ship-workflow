"""Authenticate a static evidence record against the independent agent operation."""

import importlib.util
from pathlib import Path
import re


def load(name):
    spec = importlib.util.spec_from_file_location("ship_static_proof_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dispatch = load("autonomous_static_checks")
workflow, phase, journal, runtime = dispatch.workflow, dispatch.phase, dispatch.journal, dispatch.runtime


def validate(value, repo, evidence_path, final, check_id, *, historical_seals=None, delivery=None):
    """Validate source, checker, exact response and observation before using evidence."""
    contract = Path(value["_contract_path"])
    if historical_seals is not None and historical_seals.get(str(evidence_path)) != workflow.guarded_sha(evidence_path, value):
        raise ValueError("Historical static evidence is not sealed")
    evidence = workflow.guarded_load(workflow.absolute_file(evidence_path, value), value)
    identifier = evidence.get("static_check_phase_id") if isinstance(evidence, dict) else None
    match = re.fullmatch(r"auto-static-(preflight|pre-review|gates)-([0-9a-f]{64})", identifier) if isinstance(identifier, str) else None
    if match is None:
        raise ValueError("Static evidence lacks a valid independent phase")
    stage, state_hash = match.groups()
    slice_id = evidence.get("static_check_slice_id")
    integration_ref = evidence.get("static_check_integration_checkpoint")
    if slice_id is not None:
        workflow.state.relative_path(slice_id)
        if stage != "pre-review":
            raise ValueError("Static slice evidence has the wrong stage")
    if integration_ref is not None and (slice_id is None or not isinstance(integration_ref, dict)
            or set(integration_ref) != {"path", "sha256"} or not isinstance(integration_ref.get("path"), str)):
        raise ValueError("Invalid static dependency checkpoint reference")
    slice_item = workflow.selected_slice(value, repo, slice_id, value.get("slice_schedules", {}).get(repo, {}).get("path")) if slice_id is not None else None
    checks = dispatch.declared_checks(value, repo, stage)
    if check_id not in {item["id"] for item in checks}:
        raise ValueError("Static evidence does not name a declared check")
    directory = contract.parent / "static-checks" / repo / identifier
    stem = workflow.state.digest(check_id)
    inspection, expected_evidence = directory / (stem + "-inspection.json"), directory / (stem + "-evidence.json")
    if Path(evidence_path) != expected_evidence or evidence.get("static_check_inspection_path") != str(inspection):
        raise ValueError("Static evidence has an unexpected artifact path")
    operations = contract.parent / "operations"
    start_path = contract.parent / "telemetry" / (identifier + "-start.json")
    end_path = contract.parent / "telemetry" / (identifier + "-end.json")
    declaration_path = operations / (identifier + "-dispatch.json")
    runtime.guard(contract, [inspection, start_path, end_path, declaration_path])
    start, start_hash = journal.read(start_path)
    end, _ = journal.read(end_path)
    identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                "phase_id": identifier, "phase": "static-check", "action": stage, "slice_id": slice_id}
    if integration_ref is not None:
        identity.update(integration_checkpoint_path=integration_ref["path"], integration_checkpoint_sha256=integration_ref["sha256"])
    if (not isinstance(start, dict) or not isinstance(end, dict)
            or any(start.get(key) != item or end.get(key) != item for key, item in identity.items())
            or start.get("event") != "phase-start" or end.get("event") != "phase-end"
            or end.get("status") != "passed" or end.get("start_sha256") != start_hash):
        raise ValueError("Static checker phase boundaries differ")
    history_dir = contract.parent / repo / "slices" / slice_id if slice_id is not None else contract.parent / repo
    events = workflow.history(history_dir, value)
    matches = [(path, state) for _, path, state in events if str(path) == start.get("previous_state_path")]
    if len(matches) != 1:
        raise ValueError("Static checker predecessor is missing")
    previous_path, previous = matches[0]
    statuses = {"preflight": {"initialized"}, "pre-review": {"implemented", "edited-unverified"},
                "gates": {"reviewed", "reviewed-with-findings"}}
    expected_status = {"accepted"} if integration_ref is not None else statuses[stage]
    if (previous.get("status") not in expected_status or workflow.guarded_sha(previous_path, value) != state_hash
            or any(boundary.get("previous_state_sha256") != state_hash
                   or boundary.get("previous_state_path") != str(previous_path)
                   or boundary.get("review_source_policy") != "bound" for boundary in (start, end))
            or not workflow.timestamp(previous["at"]) <= workflow.timestamp(start["at"]) <= workflow.timestamp(end["at"])):
        raise ValueError("Static checker predecessor changed")
    integration = None
    provenance = []
    if integration_ref is not None:
        checkpoint_path = integration_ref["path"]
        runtime.guard(contract, [Path(checkpoint_path)])
        if workflow.guarded_sha(checkpoint_path, value) != integration_ref["sha256"]:
            raise ValueError("Static dependency checkpoint changed")
        integration = workflow.guarded_load(checkpoint_path, value)
        if (not isinstance(integration, dict) or integration.get("mode") != "dependency-recheck"
                or integration.get("repo") != repo or integration.get("slice_id") != slice_id
                or integration.get("previous_state_path") != str(previous_path)
                or integration.get("previous_state_sha256") != state_hash
                or integration.get("contract_sha256") != workflow.guarded_sha(contract, value)
                or not isinstance(integration.get("start_manifest"), str)
                or not isinstance(integration.get("authorization_path"), str)
                or workflow.guarded_sha(integration["start_manifest"], value) != integration.get("start_manifest_sha256")
                or workflow.guarded_sha(integration["authorization_path"], value) != integration.get("authorization_sha256")):
            raise ValueError("Static dependency checkpoint does not bind its accepted slice")
        authority = workflow.guarded_load(integration["authorization_path"], value)
        if not isinstance(authority, dict):
            raise ValueError("Invalid static dependency authorization")
        if authority.get("kind") == "autonomous-slice-plan-gap-v1":
            verified = workflow.verify_slice_plan_gap_checkpoint(str(contract), repo, slice_id, checkpoint_path, integration_ref["sha256"])
            if verified != integration:
                raise ValueError("Static dependency plan-gap checkpoint changed")
        elif authority.get("kind") == "autonomous-slice-repo-review-v1":
            verified = workflow.verify_autonomous_integration_authorization(str(contract), repo,
                integration["authorization_path"], integration["authorization_sha256"])
            if verified != authority:
                raise ValueError("Static dependency authorization changed")
        else:
            raise ValueError("Static dependency checkpoint lacks autonomous authorization")
        if not {checkpoint_path, integration["start_manifest"], integration["authorization_path"]} <= set(evidence.get("artifact_paths", [])):
            raise ValueError("Static dependency checkpoint artifacts are not sealed")
        schedule, plan = workflow.checked_slice_schedule(value, repo, value["slice_schedules"][repo]["path"])
        items = {item["id"]: item for item in schedule["slices"]}
        position = next(index for index, (_, path, _) in enumerate(events) if path == previous_path)
        prior_events = events[:position + 1]
        siblings = {}
        bindings = integration.get("slice_states")
        if not isinstance(bindings, dict):
            raise ValueError("Static dependency checkpoint lacks sibling states")
        for sibling, binding in bindings.items():
            if not isinstance(sibling, str) or not isinstance(binding, dict) or not isinstance(binding.get("path"), str):
                raise ValueError("Invalid static dependency sibling binding")
            workflow.state.relative_path(sibling)
            rows = workflow.history(contract.parent / repo / "slices" / sibling, value)
            matches = [index for index, (_, path, _) in enumerate(rows) if str(path) == binding.get("path")]
            if len(matches) != 1:
                raise ValueError("Static dependency sibling state is missing")
            siblings[sibling] = rows[:matches[0] + 1]
        source = workflow.manifest(value, repo, integration["start_manifest"])
        request = {"status": "pre-review-passed", "action": "dependency-recheck", "integration_path": checkpoint_path,
                   "source_manifest": integration["start_manifest"], "base_manifest": previous["base_manifest"],
                   "touched": previous["touched"]}
        _, provenance, _ = workflow.integration_checkpoint(value, repo, str(contract), plan, items, slice_id,
            previous, prior_events, request, source, sibling_histories=siblings)
        if historical_seals is not None and any(historical_seals.get(path) != workflow.guarded_sha(path, value)
                                                for path in provenance):
            raise ValueError("Static dependency provenance is not fully sealed")
    boundary_manifest = workflow.manifest(value, repo, integration["start_manifest"] if integration else previous["source_manifest"])
    source_path, manifest = (dispatch.slice_source(contract, value, repo, slice_id, identifier, previous, create=False,
                         fresh=historical_seals is None, expected_source_path=integration["start_manifest"] if integration else None)
                             if slice_id is not None else (previous["source_manifest"], boundary_manifest))
    workflow.state.match_source(manifest, final, workflow.repo_read_excludes(value, repo))
    for boundary in (start, end):
        source = boundary.get("review_source")
        if (not isinstance(source, dict) or source.get("state_sha256") != state_hash
                or source.get("contract_sha256") != workflow.guarded_sha(contract, value)
                or not isinstance(source.get("manifest"), dict)):
            raise ValueError("Static checker source boundary changed")
        workflow.state.match_source(source["manifest"], boundary_manifest, workflow.repo_read_excludes(value, repo))
    if not (workflow.timestamp(start["at"]) <= workflow.timestamp(start["review_source"].get("observed_at"))
            <= workflow.timestamp(end["at"]) <= workflow.timestamp(end["review_source"].get("observed_at"))):
        raise ValueError("Static checker source observation times are inconsistent")
    task = phase.agent_operation.load_task(operations, identifier, check_live_role=False)
    declaration, _ = journal.read(declaration_path)
    phase.agent_operation.validate_dispatch(task, declaration, start)
    sites = {name for name, item in manifest["files"].items() if item != workflow.state.MISSING}
    inputs = dispatch.local_inputs(contract, value, repo, identifier, checks, create=False,
                                   fresh=historical_seals is None)
    external = dispatch.external_inputs(contract, value, repo, identifier, checks, create=False,
                                        fresh=historical_seals is None)
    for entry in inputs.values():
        sites.update(row["snapshot"] for row in entry["rows"])
    for entry in external.values():
        sites.update(row["path"] for row in entry["rows"])
    selected_delivery = evidence.get("static_check_delivery_manifest")
    expected_delivery = (bool(previous.get("deliverable_manifest_path")) if slice_id is not None else
                         stage in {"pre-review", "gates"} and bool(value.get("deliverables", {}).get(repo)))
    if expected_delivery:
        if (not isinstance(selected_delivery, dict) or set(selected_delivery) != {"path", "sha256"}
                or selected_delivery["sha256"] != workflow.guarded_sha(selected_delivery["path"], value)
                or selected_delivery["path"] not in evidence.get("artifact_paths", [])):
            raise ValueError("Static check deliverable manifest changed")
        selected_path = Path(selected_delivery["path"])
        if slice_id is None and stage == "pre-review" and selected_path.parent.parent != contract.parent / "deliverables" / repo / ("auto-" + state_hash):
            raise ValueError("Static check deliverable selection has the wrong predecessor")
        if (stage == "gates" or slice_id is not None) and selected_delivery["path"] != previous.get("deliverable_manifest_path"):
            raise ValueError("Static gate deliverable selection differs from review")
    elif selected_delivery is not None:
        raise ValueError("Static check has an unexpected deliverable selection")
    delivery_capture, delivery_artifacts = dispatch.delivery_sites(value, repo, selected_delivery,
        historical=historical_seals is not None, slice_item=slice_item)
    sites.update(delivery_capture)
    if not set(delivery_artifacts) <= set(evidence.get("artifact_paths", [])):
        raise ValueError("Static evidence lacks captured deliverable artifacts")
    prefix = phase.static_check_prefix(value, repo, stage, slice_id, previous_path, previous, integration_ref)
    expected_prompt = prefix + dispatch.prompt_for(contract, value, repo, stage, previous, checks, sites, inputs, external,
                                                   selected_delivery, source_path if slice_id is not None else None)
    if task.get("role") != "plan-checker" or task.get("session_id") is not None or task.get("prompt") != expected_prompt:
        raise ValueError("Static checker task differs from its declared checks")
    operation_paths = workflow.agent_operation_seals(str(contract), value, end)
    if not operation_paths:
        raise ValueError("Static checker operation evidence is missing")
    observed = phase.agent_operation.inspect(operations, identifier, recorded_end=end)
    if observed.get("status") not in {"result", "recovered-result"}:
        raise ValueError("Static checker response is unavailable")
    agent = observed["agent"]
    if agent.get("status") != "completed" or agent.get("session_id") != end.get("agent_id"):
        raise ValueError("Static checker identity changed")
    workflow.require_independent_checker(value, agent["session_id"])
    response = dispatch.result_format.decode(agent.get("result"), checks, sites)
    entries = response.get("checks")
    if not isinstance(entries, list):
        raise ValueError("Static checker did not return observations")
    row = next(item for item in entries if item["id"] == check_id)
    if row["status"] != "passed":
        raise ValueError("Static checker did not pass this check")
    own = ({item["snapshot"] for item in inputs.get(check_id, {}).get("rows", [])}
           | {item["path"] for item in external.get(check_id, {}).get("rows", [])})
    if not set(row["sites"]) <= set(manifest["files"]) | set(delivery_capture) | own:
        raise ValueError("Static checker cited another check's input")
    if not own <= set(row["sites"]):
        raise ValueError("Static checker did not inspect every declared input snapshot")
    captured = dict(manifest["files"])
    captured.update(delivery_capture)
    for entry in inputs.values():
        captured.update({item["snapshot"]: item["sha256"] for item in entry["rows"]})
    for entry in external.values():
        captured.update({item["path"]: item["sha256"] for item in entry["rows"]})
    expected_inspection = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "phase_id": identifier,
        "state_path": str(previous_path), "state_sha256": state_hash, "check_id": check_id,
        "status": row["status"], "assertion": row["assertion"], "reason": row["reason"],
        "sites": {site: captured[site] for site in row["sites"]}}
    if slice_id is not None:
        expected_inspection["slice_id"] = slice_id
    if integration_ref is not None:
        expected_inspection["integration_checkpoint"] = integration_ref
    snapshot = inputs.get(check_id)
    if snapshot and (evidence.get("local_input_binding") != snapshot["registry"]
                     or not {snapshot["registry"]["path"], *[item["snapshot"] for item in snapshot["rows"]]}
                            <= set(evidence.get("artifact_paths", []))):
        raise ValueError("Static evidence lacks its captured inputs")
    final_external = dispatch.external_inputs(contract, value, repo, identifier, checks, create=False,
                                              fresh=historical_seals is None, after=True).get(check_id)
    if final_external and (evidence.get("input_bindings") != {"before": final_external["before"],
                                                             "after": final_external["after"]}
            or not {final_external["before"]["path"], final_external["after"]["path"]}
                   <= set(evidence.get("artifact_paths", []))):
        raise ValueError("Static evidence lacks its STORE boundaries")
    if (workflow.guarded_load(inspection, value) != expected_inspection or evidence.get("assertion") != row["assertion"]
            or evidence.get("claims") != [{"id": check_id, "assertion": row["assertion"]}]
            or evidence.get("before_manifest") != source_path
            or evidence.get("after_manifest") != source_path
            or not {str(inspection), str(start_path), str(end_path), *operation_paths} <= set(evidence.get("artifact_paths", []))):
        raise ValueError("Static evidence differs from the checker response")
    if stage in {"pre-review", "gates"}:
        return [*workflow.proof(value, repo, evidence_path, final, check_id, "checker", historical_seals=historical_seals,
                               delivery=delivery), *provenance]
    return workflow.proof(value, repo, evidence_path, final, check_id, "checker", historical_seals=historical_seals)


def require_independent_author(value, author):
    """Do not let an author reuse a sealed preflight inspector's identity."""
    if (not any(check.get("kind") == "static" for group in ("preflight_checks", "pre_review_checks", "required_gates")
                for checks in value.get(group, {}).values() for check in checks)
            and not any(item.get("kind") == "static" and workflow.contract_rules.is_autonomous_prerequisite(item)
                        for item in value.get("prerequisites", []))):
        return
    root = Path(value["_contract_path"]).parent
    for repo in value["repos"]:
        histories = [root / repo]
        slices = root / repo / "slices"
        if workflow.guarded_exists(slices, value):
            histories.extend(slices / name for name in workflow.guarded_names(slices, value)
                             if workflow.guard_path(slices / name, value).is_dir())
        for _, _, event in (event for directory in histories for event in workflow.history(directory, value)):
            seals = event.get("artifact_hashes", {})
            if event.get("status") == "ready" and event.get("preflight_path"):
                report_path = event["preflight_path"]
                if seals.get(report_path) != workflow.guarded_sha(report_path, value):
                    raise ValueError("Static preflight report is not sealed")
                report = workflow.guarded_load(report_path, value)
                paths = report.get("evidence_paths", [])
                supplied = report.get("prerequisite_evidence_paths", {})
                if isinstance(supplied, dict):
                    paths = [*paths, *supplied.values()]
            elif event.get("status") == "pre-review-passed":
                paths = event.get("pre_review_evidence_paths", [])
            elif event.get("status") == "gates-passed":
                paths = event.get("gate_evidence_paths", [])
            else:
                continue
            for path in paths:
                record = workflow.guarded_load(path, value)
                identifier = record.get("static_check_phase_id") if isinstance(record, dict) else None
                if not identifier:
                    continue
                workflow.state.text(author, "implementation author")
                end_path = root / "telemetry" / (identifier + "-end.json")
                runtime.guard(value["_contract_path"], [end_path])
                if seals.get(str(end_path)) != workflow.guarded_sha(end_path, value):
                    raise ValueError("Static check inspector is not sealed")
                end, _ = journal.read(end_path)
                if not isinstance(end.get("agent_id"), str) or end["agent_id"] == author:
                    raise ValueError("Implementation author must be independent of static preflight inspectors and other static check inspectors")
