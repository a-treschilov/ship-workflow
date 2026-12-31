"""Observe declared static checks using an independent, source-bound agent."""

import importlib.util
import json
import os
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_static_checks_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


review = load("autonomous_review")
result_format = load("static_check_result")
phase, workflow, journal = review.phase, review.workflow, review.journal
runtime = phase.agent_operation.runtime_access


def declared_checks(value, repo, stage):
    group = {"preflight": "preflight_checks", "pre-review": "pre_review_checks", "gates": "required_gates"}[stage]
    checks = list(value[group][repo])
    if stage == "preflight":
        checks.extend(item for item in value.get("prerequisites", [])
                      if item.get("repo") == repo and workflow.contract_rules.is_autonomous_prerequisite(item))
    return [item for item in checks if item.get("kind") == "static"]


def prompt_for(contract, value, repo, stage, previous, checks, sites, inputs=None, external=None, delivery=None,
               source_path=None):
    context = {"contract_path": str(contract), "repo": repo, "repo_path": value["repo_paths"][repo],
               "stage": stage, "source_manifest": source_path or previous["source_manifest"], "checks": checks,
               "captured_sites": sorted(sites), "read_excludes": workflow.repo_read_excludes(value, repo)}
    if inputs:
        context["input_snapshots"] = inputs
    if external:
        context["external_inputs"] = external
    if delivery:
        context["deliverable_manifest"] = delivery
    return ("RESULT_MODE=static-check\nIndependently inspect each declared static check using only the captured "
            "sites and permitted reads. Do not edit files or execute commands. Return one JSON observation per "
            "check as specified by the installed plan-checker role; report unavailable or inconclusive checks "
            "honestly. Never use static inspection to claim an empirical result.\nInputs (JSON):\n"
            + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n")


def delivery_sites(value, repo, delivery, *, historical=False, slice_item=None):
    if not delivery:
        return {}, []
    paths = workflow.validate_deliverables(value, repo, delivery["path"], historical=historical, slice_item=slice_item)
    sites = {str(path): workflow.guarded_sha(path, value) for path in paths}
    record = workflow.guarded_load(delivery["path"], value)
    for row in record.get("deliverables", []):
        if row.get("store"):
            sites[row["path"]] = row["sha256"]
    return sites, [str(path) for path in paths]


def slice_source(contract, value, repo, slice_id, identifier, previous, *, create, fresh=True, expected_source_path=None):
    """Capture the whole declared slice-check scope without replacing its original baseline."""
    if previous.get("slice_id") != slice_id:
        raise ValueError("Slice inspection source belongs to another slice")
    events = workflow.history(contract.parent / repo, value)
    if not events or events[0][2].get("status") != "initialized":
        raise ValueError("Slice inspection requires the initialized repository scope")
    initial = events[0][2]
    scope = sorted(set(previous.get("touched", [])) | set(initial.get("source_scope", [])))
    directory = contract.parent / "static-checks" / repo / identifier
    source_path = directory / "slice-source.json"
    runtime.guard(contract, [directory, source_path])
    if not workflow.guarded_exists(source_path, value):
        if not create:
            raise ValueError("Slice inspection source capture is unavailable")
        capture = workflow.state.capture(value["repo_paths"][repo], scope, initial.get("excludes", []),
                                         workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
        with workflow.state.open_directory(directory, create=True):
            pass
        review.review.publish_once(source_path, capture)
    captured = (workflow.fresh(value, repo, str(source_path), scope, initial.get("excludes", [])) if fresh
                else workflow.manifest(value, repo, str(source_path)))
    expected = (workflow.manifest(value, repo, expected_source_path) if expected_source_path is not None
                else workflow.event_manifest(value, repo, previous))
    names = workflow.state.PathNames(value["repo_paths"][repo], workflow.repo_read_excludes(value, repo))
    original, observed = names.files(expected["files"]), names.files(captured["files"])
    compared = observed if expected_source_path is not None or previous.get("integration_path") else original
    if (captured.get("repo_path") != expected.get("repo_path") or captured.get("head") != expected.get("head")
            or any(original.get(name, workflow.state.MISSING) != observed.get(name, workflow.state.MISSING)
                   for name in compared)):
        raise ValueError("Slice inspection source differs from its predecessor")
    return str(source_path), captured


def materialize(contract, value, repo, previous_path, previous, identifier, checks, observations, inputs=None, external=None,
                delivery=None, source_path=None, slice_id=None, slice_item=None, integration=None):
    """Record actual passed inspections; these records do not advance the lifecycle."""
    directory = contract.parent / "static-checks" / repo / identifier
    runtime.guard(contract, [directory])
    with workflow.state.open_directory(directory, create=True):
        pass
    start_path = contract.parent / "telemetry" / (identifier + "-start.json")
    end_path = contract.parent / "telemetry" / (identifier + "-end.json")
    end, _ = journal.read(end_path)
    operation_paths = workflow.agent_operation_seals(str(contract), value, end)
    if not operation_paths:
        raise ValueError("Static inspection lacks operation evidence")
    source_path = source_path or previous["source_manifest"]
    manifest = workflow.manifest(value, repo, source_path)
    delivery_capture, delivery_artifacts = delivery_sites(value, repo, delivery, slice_item=slice_item)
    by_id = {item["id"]: item for item in observations}
    paths = {}
    for check in checks:
        entry = by_id[check["id"]]
        stem = workflow.state.digest(check["id"])
        inspection = directory / (stem + "-inspection.json")
        output = directory / (stem + "-evidence.json")
        runtime.guard(contract, [inspection, output])
        snapshot = (inputs or {}).get(check["id"])
        captured = dict(manifest["files"])
        captured.update(delivery_capture)
        if snapshot:
            captured.update({row["snapshot"]: row["sha256"] for row in snapshot["rows"]})
        store = (external or {}).get(check["id"])
        if store:
            captured.update({row["path"]: row["sha256"] for row in store["rows"]})
        observed = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "phase_id": identifier,
                    "state_path": str(previous_path), "state_sha256": workflow.guarded_sha(previous_path, value),
                    "check_id": check["id"], "status": entry["status"], "assertion": entry["assertion"],
                    "reason": entry["reason"], "sites": {site: captured[site] for site in entry["sites"]}}
        if slice_id is not None:
            observed["slice_id"] = slice_id
        if integration is not None:
            observed["integration_checkpoint"] = integration["reference"]
        review.review.publish_once(inspection, observed)
        body = {"kind": "static", "status": "passed", "producer": "checker", "assertion": entry["assertion"],
                "environment": check.get("environment") or "Captured repository source",
                "data_scope": check.get("data_scope") or "Declared static check",
                "claims": [{"id": check["id"], "assertion": entry["assertion"]}],
                "before_manifest": source_path, "after_manifest": source_path,
                "artifact_paths": [str(inspection), str(start_path), str(end_path), *operation_paths],
                "static_check_phase_id": identifier, "static_check_inspection_path": str(inspection)}
        if slice_id is not None:
            body["static_check_slice_id"] = slice_id
        if integration is not None:
            body["static_check_integration_checkpoint"] = integration["reference"]
            body["artifact_paths"].extend([integration["reference"]["path"], integration["start_manifest"],
                                           integration["authorization_path"]])
        if snapshot:
            body["local_input_binding"] = snapshot["registry"]
            body["artifact_paths"].extend([snapshot["registry"]["path"], *[row["snapshot"] for row in snapshot["rows"]]])
        if store:
            body["input_bindings"] = {"before": store["before"], "after": store["after"]}
            body["artifact_paths"].extend([store["before"]["path"], store["after"]["path"]])
        if delivery:
            body["static_check_delivery_manifest"] = delivery
            body["artifact_paths"].extend(delivery_artifacts)
            binding, _ = workflow.deliverable_binding(value, repo, delivery["path"], slice_item=slice_item)
            if binding is not None:
                body["deliverable_binding"] = binding
        if check.get("command") or check.get("argv"):
            body["command"] = workflow.check_command(check)
        prepared = workflow.prepare_evidence_record(str(contract), repo, body)
        if not workflow.guarded_exists(output, value):
            workflow.record_evidence_record(str(contract), repo, body, str(output))
        actual = workflow.guarded_load(output, value)
        if actual != prepared:
            raise ValueError("Static inspection evidence changed")
        workflow.proof(value, repo, str(output), manifest, check["id"], "checker")
        paths[check["id"]] = str(output)
    return paths


def local_inputs(contract, value, repo, identifier, checks, *, create, fresh=True):
    """Capture declared local inputs once and bind every resume to the same bytes."""
    result = {}
    for check in checks:
        paths = [path for path in check.get("input_paths", []) if path not in check.get("external_input_stores", {})]
        if not paths:
            continue
        directory = contract.parent / "static-checks" / repo / identifier / (workflow.state.digest(check["id"]) + "-inputs")
        registry = directory / "manifest.json"
        runtime.guard(contract, [directory, registry])
        if not workflow.guarded_exists(registry, value):
            if not create:
                raise ValueError("Static check input snapshot is unavailable")
            workflow._check_inputs.snapshot_inputs(paths, directory, value["repo_paths"][repo],
                workflow.repo_read_excludes(value, repo), value=value, pinned_out_dir=directory)
        rows = workflow.guarded_load(registry, value)
        if (not isinstance(rows, list) or len(rows) != len(paths)
                or any(not isinstance(row, dict) or set(row) != {"path", "snapshot", "sha256"} for row in rows)
                or [row["path"] for row in rows] != paths):
            raise ValueError("Static check input registry changed")
        for index, row in enumerate(rows):
            if (row["snapshot"] != str(directory / (str(index) + ".input"))
                    or workflow.guarded_sha(row["snapshot"], value) != row["sha256"]):
                raise ValueError("Static check input snapshot changed")
        if fresh:
            workflow._check_inputs.check_inputs_unchanged([str(registry)], value)
        result[check["id"]] = {"registry": {"path": str(registry), "sha256": workflow.guarded_sha(registry, value)},
                               "rows": rows}
    return result


def external_inputs(contract, value, repo, identifier, checks, *, create, fresh=True, after=False):
    """Bind STORE versions before dispatch and after the independent inspection."""
    result = {}
    for check in checks:
        declared = check.get("external_input_stores", {})
        if not declared:
            continue
        directory = contract.parent / "static-checks" / repo / identifier / (workflow.state.digest(check["id"]) + "-inputs")
        before_path, after_path = directory / "external-before.json", directory / "external-after.json"
        runtime.guard(contract, [directory, before_path, after_path])
        if not workflow.guarded_exists(before_path, value):
            if not create:
                raise ValueError("Static check STORE observation is unavailable")
            with workflow.state.open_directory(directory, create=True):
                pass
            rows = workflow._check_inputs.external_input_rows(value, check, command_input=True)
            review.review.publish_once(before_path, {"schema_version": workflow.VERSION, "run_id": value["run_id"],
                "repo": repo, "check_id": check["id"], "boundary": "before", "inputs": rows})
        before = workflow.guarded_load(before_path, value)
        rows = before.get("inputs") if isinstance(before, dict) else None
        if (not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)
                or [(row.get("path"), row.get("store")) for row in rows] != sorted(declared.items())
                or any(not isinstance(row.get("sha256"), str) for row in rows)
                or any(before.get(k) != v for k, v in {"schema_version": workflow.VERSION, "run_id": value["run_id"],
                       "repo": repo, "check_id": check["id"], "boundary": "before"}.items())):
            raise ValueError("Static check STORE observation changed")
        if fresh and workflow._check_inputs.external_input_rows(value, check, command_input=True) != rows:
            raise ValueError("Static check STORE input changed")
        reference = {"path": str(before_path), "sha256": workflow.guarded_sha(before_path, value)}
        entry = {"before": reference, "rows": rows}
        if after:
            if not workflow.guarded_exists(after_path, value):
                if not create:
                    raise ValueError("Static check final STORE observation is unavailable")
                review.review.publish_once(after_path, {**before, "boundary": "after"})
            if workflow.guarded_load(after_path, value) != {**before, "boundary": "after"}:
                raise ValueError("Static check STORE boundaries differ")
            entry["after"] = {"path": str(after_path), "sha256": workflow.guarded_sha(after_path, value)}
        result[check["id"]] = entry
    return result


def before_slice_checks(project, contract, value, repo, slice_id, state_path, host, executable, *, verify_models=True,
                        integration_path=None):
    """Dispatch a slice inspection once, then let its existing check worker reconcile."""
    if not declared_checks(value, repo, "pre-review"):
        return None
    state_hash = workflow.guarded_sha(state_path, value)
    task = contract.parent / "operations" / ("auto-slice-pre-review-" + state_hash + "-gate-task.json")
    runtime.guard(contract, [task])
    if phase.artifact_exists(task):
        return None
    result = advance(project, contract, repo, host, executable, stage="pre-review", slice_id=slice_id,
                     verify_models=verify_models, integration_path=integration_path)
    return None if result.get("status") == "observed" else result


def advance(project_root, contract_path, repo, host, executable, *, stage, verify_models=True, slice_id=None,
            integration_path=None):
    """Start or observe a static checker without advancing the lifecycle."""
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Static checks require absolute project and contract paths")
    groups = {"preflight": ("preflight_checks", {"initialized"}),
              "pre-review": ("pre_review_checks", {"implemented", "edited-unverified"}),
              "gates": ("required_gates", {"reviewed", "reviewed-with-findings"})}
    if stage not in groups:
        raise ValueError("Unknown static check stage")
    value = workflow.contract(str(contract))
    if value.get("autonomy") is None or repo not in value["repos"]:
        raise ValueError("Static checks require an autonomous repository")
    group, statuses = groups[stage]
    checks = declared_checks(value, repo, stage)
    if not checks:
        return {"status": "not-needed", "stage": stage}
    if (slice_id is not None and stage != "pre-review") or (integration_path is not None and slice_id is None):
        raise ValueError("Slice static checks require the pre-review stage")
    slice_item = workflow.selected_slice(value, repo, slice_id, value.get("slice_schedules", {}).get(repo, {}).get("path")) if slice_id is not None else None
    directory = contract.parent / repo / "slices" / slice_id if slice_id is not None else contract.parent / repo
    events = workflow.history(directory, value)
    if not events or events[-1][2].get("status") not in ({"accepted"} if integration_path is not None else statuses):
        raise ValueError("Static checks require the current stage predecessor")
    workflow.validate_history(str(contract), repo)
    if slice_id is not None:
        workflow.audit_slice_history(str(contract), repo, slice_id, strict=True)
    previous_path, previous = events[-1][1:]
    integration = None
    if integration_path is not None:
        checkpoint_path = Path(integration_path)
        runtime.guard(contract, [checkpoint_path])
        digest = workflow.guarded_sha(checkpoint_path, value)
        saved = load("autonomous_slice_checks").integration_checkpoint(contract, value, repo, slice_id,
                                                                          str(checkpoint_path), digest)
        if (saved.get("mode") != "dependency-recheck" or saved.get("previous_state_path") != str(previous_path)
                or saved.get("previous_state_sha256") != workflow.guarded_sha(previous_path, value)):
            raise ValueError("Static dependency checkpoint differs from the accepted slice")
        integration = {"reference": {"path": str(checkpoint_path), "sha256": digest},
                       "start_manifest": saved["start_manifest"], "authorization_path": saved["authorization_path"]}
    scope = sorted(set(previous.get("scope", previous.get("touched", []))) | set(previous.get("source_scope", [])))
    if slice_id is not None and previous.get("integration_path"):
        scope = sorted(set(scope) | set(workflow.event_manifest(value, repo, previous)["files"]))
    boundary_path = integration["start_manifest"] if integration else previous["source_manifest"]
    if integration:
        scope = sorted(workflow.manifest(value, repo, boundary_path)["files"])
    boundary_manifest = workflow.fresh(value, repo, boundary_path, scope, previous.get("excludes", []))
    identifier = "auto-static-" + stage + "-" + workflow.guarded_sha(previous_path, value)
    delivery = None
    if slice_id is not None and previous.get("deliverable_manifest_path"):
        manifest_path = previous["deliverable_manifest_path"]
        workflow.deliverable_binding(value, repo, manifest_path, slice_item=slice_item)
        delivery = {"path": manifest_path, "sha256": workflow.guarded_sha(manifest_path, value)}
    elif slice_id is None and stage == "pre-review" and value.get("deliverables", {}).get(repo):
        manifest_path = load("autonomous_gates").deliverable_snapshot(project, contract, value, repo, previous,
                                                                        workflow.guarded_sha(previous_path, value), create=True)
        delivery = {"path": manifest_path, "sha256": workflow.guarded_sha(manifest_path, value)}
    elif stage == "gates":
        workflow.check_delivery(value, repo, "required_gates")
        manifest_path = previous.get("deliverable_manifest_path")
        if manifest_path:
            delivery = {"path": manifest_path, "sha256": workflow.guarded_sha(manifest_path, value)}
    delivery_capture, _ = delivery_sites(value, repo, delivery, slice_item=slice_item)
    operations = contract.parent / "operations"
    task_path = operations / (identifier + "-task.json")
    end_path = contract.parent / "telemetry" / (identifier + "-end.json")
    runtime.guard(contract, [operations, task_path, end_path])
    source_path, manifest = (slice_source(contract, value, repo, slice_id, identifier, previous,
                                         create=not phase.artifact_exists(task_path),
                                         expected_source_path=integration["start_manifest"] if integration else None)
                             if slice_id is not None else (previous["source_manifest"], boundary_manifest))
    sites = {name for name, item in manifest["files"].items() if item != workflow.state.MISSING}
    sites.update(delivery_capture)
    inputs = local_inputs(contract, value, repo, identifier, checks, create=not phase.artifact_exists(task_path))
    external = external_inputs(contract, value, repo, identifier, checks, create=not phase.artifact_exists(task_path))
    for entry in inputs.values():
        sites.update(row["snapshot"] for row in entry["rows"])
    for entry in external.values():
        sites.update(row["path"] for row in entry["rows"])
    if not phase.artifact_exists(end_path):
        if not phase.artifact_exists(task_path):
            if verify_models:
                review.ensure_models(project, contract, host)
            worker = phase.start(project, contract, identifier, "static-check", repo, host, executable,
                                 prompt_for(contract, value, repo, stage, previous, checks, sites, inputs, external, delivery,
                                            source_path if slice_id is not None else None),
                                 phase_fields={"action": stage, **({"slice_id": slice_id} if slice_id is not None else {}),
                                    **({"integration_checkpoint_path": integration["reference"]["path"],
                                        "integration_checkpoint_sha256": integration["reference"]["sha256"]} if integration else {})})
            return {"status": "running", "phase_id": identifier, "worker_pid": worker["worker_pid"]}
        observed = phase.agent_operation.inspect(operations, identifier)
        if observed["status"] in {"running", "uncertain"}:
            return {"status": ("blocked" if observed.get("binding_status") == "unverified"
                               and observed["status"] == "uncertain" else observed["status"]),
                    "phase_id": identifier,
                    **({"reason": observed["binding_reason"], "observation": observed}
                       if observed.get("binding_status") == "unverified" else {})}
        if observed["status"] == "absent":
            return {"status": "blocked", "phase_id": identifier,
                    "reason": "Static checker did not publish an intent; reconciliation is required",
                    "observation": {"status": "unavailable", "possibly_live": True},
                    "reconciliation_required": True, "next_action": "observe"}
        try:
            phase.agent_operation.require_phase_status(observed, "passed")
            outcome = "passed"
        except ValueError:
            outcome = "blocked"
        finished = phase.finish(project, contract, identifier, status=outcome)
        if finished["status"] != "recorded":
            return {"status": finished["status"], "phase_id": identifier}
    end, _ = journal.read(end_path)
    if end.get("status") != "passed":
        observation = phase.agent_operation.inspect(operations, identifier, recorded_end=end)
        reason = (phase.agent_operation.reported_blocker_reason(observation)
                  or observation.get("error") or observation.get("process", {}).get("error")
                  or "Static checker did not complete")
        return {"status": "blocked", "phase_id": identifier, "reason": reason, "observation": observation}
    start_path = contract.parent / "telemetry" / (identifier + "-start.json")
    declaration_path = operations / (identifier + "-dispatch.json")
    runtime.guard(contract, [start_path, declaration_path])
    start, start_hash = journal.read(start_path)
    declaration, _ = journal.read(declaration_path)
    task = phase.agent_operation.load_task(operations, identifier, check_live_role=False)
    phase.agent_operation.validate_dispatch(task, declaration, start)
    anchor, prefix = phase.static_check_anchor(contract, repo, stage, slice_id, integration_path)
    expected_prompt = prefix + prompt_for(contract, value, repo, stage, previous, checks, sites, inputs, external, delivery,
                                          source_path if slice_id is not None else None)
    if (task.get("role") != "plan-checker" or task.get("session_id") is not None
            or task.get("cwd") != str(project) or task.get("prompt") != expected_prompt
            or any(start.get(key) != item or end.get(key) != item for key, item in anchor.items())
            or any(start.get(key) != item or end.get(key) != item for key, item in
                   {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                    "phase_id": identifier, "phase": "static-check", "action": stage, "slice_id": slice_id}.items())
            or start.get("event") != "phase-start" or end.get("event") != "phase-end"
            or end.get("start_sha256") != start_hash or not workflow.agent_operation_seals(str(contract), value, end)):
        raise ValueError("Static checker operation is not bound to its declared stage and source")
    for boundary in (start, end):
        source = boundary.get("review_source")
        if (not isinstance(source, dict) or source.get("state_sha256") != anchor["previous_state_sha256"]
                or source.get("contract_sha256") != workflow.guarded_sha(contract, value)
                or not isinstance(source.get("manifest"), dict)):
            raise ValueError("Static checker source observation changed")
        workflow.state.match_source(source["manifest"], boundary_manifest, workflow.repo_read_excludes(value, repo))
    observed = phase.agent_operation.inspect(operations, identifier, recorded_end=end)
    if observed.get("status") not in {"result", "recovered-result"}:
        return {"status": "blocked", "phase_id": identifier, "reason": "Static checker result is unavailable"}
    agent = observed["agent"]
    if agent.get("status") != "completed" or agent.get("session_id") != end.get("agent_id"):
        raise ValueError("Static checker response identity changed")
    workflow.require_independent_checker(value, agent.get("session_id"))
    response = result_format.decode(agent.get("result"), checks, sites)
    if response.get("status") in {"blocked", "interrupted", "failed"}:
        return {"status": "blocked", "phase_id": identifier, "reason": response["reason"]}
    for item in response["checks"]:
        own = ({row["snapshot"] for row in inputs.get(item["id"], {}).get("rows", [])}
               | {row["path"] for row in external.get(item["id"], {}).get("rows", [])})
        if not set(item["sites"]) <= set(manifest["files"]) | set(delivery_capture) | own:
            raise ValueError("Static checker cited another check's input")
        if item["status"] == "passed" and not own <= set(item["sites"]):
            raise ValueError("Static checker did not inspect every declared input snapshot")
    workflow.fresh(value, repo, boundary_path, scope, previous.get("excludes", []))
    passed_ids = {item["id"] for item in response["checks"] if item["status"] == "passed"}
    locks = phase.agent_operation.phase_locks(str(contract), value, {"repo": repo, "phase": "static-check"}, "plan-checker")
    deadline = journal.autonomous_deadline(str(contract))
    descriptors = journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None)
    try:
        latest = workflow.history(directory, value)
        if not latest or latest[-1][1] != previous_path or workflow.guarded_sha(previous_path, value) != anchor["previous_state_sha256"]:
            raise ValueError("Static check source state changed before evidence recording")
        workflow.fresh(value, repo, boundary_path, scope, previous.get("excludes", []))
        if slice_id is not None:
            slice_source(contract, value, repo, slice_id, identifier, previous, create=False,
                         expected_source_path=integration["start_manifest"] if integration else None)
        if integration is not None:
            load("autonomous_slice_checks").integration_checkpoint(contract, value, repo, slice_id,
                integration["reference"]["path"], integration["reference"]["sha256"])
        if delivery and slice_id is not None:
            workflow.deliverable_binding(value, repo, delivery["path"], slice_item=slice_item)
            if workflow.guarded_sha(delivery["path"], value) != delivery["sha256"]:
                raise ValueError("Slice static check deliverable changed")
        elif delivery and stage == "pre-review":
            selected = load("autonomous_gates").deliverable_snapshot(project, contract, value, repo, previous,
                                                                       anchor["previous_state_sha256"], create=False)
            if selected != delivery["path"] or workflow.guarded_sha(selected, value) != delivery["sha256"]:
                raise ValueError("Static check deliverable selection changed")
        elif stage == "gates":
            workflow.check_delivery(value, repo, "required_gates")
        external = external_inputs(contract, value, repo, identifier, checks, create=True, after=True)
        evidence = (materialize(contract, value, repo, previous_path, previous, identifier,
                                [item for item in checks if item["id"] in passed_ids], response["checks"], inputs, external,
                                delivery, source_path if slice_id is not None else None, slice_id, slice_item, integration)
                    if passed_ids else {})
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
    if len(passed_ids) != len(checks):
        return {"status": "blocked", "phase_id": identifier, "reason": "Static checks include failed or unverified observations",
                "checks": response["checks"], "evidence_paths": evidence}
    return {"status": "observed", "phase_id": identifier, "checks": response["checks"], "evidence_paths": evidence}
