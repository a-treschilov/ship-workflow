"""Capture the real starting source for a new slice author."""

from pathlib import Path
import importlib.util
import json


def gate_components():
    modules = []
    for name in ("slice_gate_failure", "autonomous_slice_checks"):
        spec = importlib.util.spec_from_file_location("ship_slice_binding_" + name, Path(__file__).with_name(name + ".py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        modules.append(module)
    return modules


def integration_context(contract, value, repo, slice_id, repair_event, ready_path, *, workflow, recorded=None):
    """Bind a slice-review repair to the in-progress repo integration reservation."""
    policies, _ = workflow.helper_contract_binding(str(contract), workflow.read_policy(value),
                                                    value.get("_expected_contract_sha256"))
    if policies:
        value = workflow.with_read_policy(value, policies)
    checkpoint_path = repair_event.get("integration_path")
    workflow.require(isinstance(checkpoint_path, str), "Slice review repair lacks its integration checkpoint")
    workflow.guard_path(checkpoint_path, value)
    checkpoint_sha = workflow.guarded_sha(checkpoint_path, value)
    workflow.require(repair_event.get("artifact_hashes", {}).get(checkpoint_path) == checkpoint_sha,
                     "Slice review repair checkpoint is not sealed")
    checkpoint = workflow.guarded_load(checkpoint_path, value)
    workflow.require(checkpoint.get("slice_id") == slice_id, "Slice review repair has another checkpoint")
    authority = workflow.guarded_load(checkpoint["authorization_path"], value)
    plan_gap = authority.get("kind") == "autonomous-slice-plan-gap-v1"
    failed_check = authority.get("kind") == "autonomous-slice-failed-check-v2"
    if failed_check:
        workflow.require(not policies, "Failed-check review repair requires unrestricted read policy")
        checked = workflow.verify_failed_check_checkpoint(str(contract), repo, slice_id, checkpoint_path, checkpoint_sha)
        if recorded is None:
            reserved = workflow.pending_slice_failed_check(str(contract), repo)
        else:
            workflow.require(isinstance(recorded, dict) and set(recorded) == {"checkpoint", "reservation"}
                             and isinstance(recorded["reservation"], dict)
                             and set(recorded["reservation"]) == {"path", "sha256"},
                             "Invalid integration repair observation")
            reference = recorded["reservation"]
            reserved = workflow.verify_failed_check_reservation_historical(str(contract), repo, reference["path"], reference["sha256"])
        workflow.require(reserved is not None and checked["reservation_path"] == reserved["path"]
                         and checked["reservation_sha256"] == reserved["sha256"]
                         and reserved["reference"] == {"path": checked["authorization_path"], "sha256": checked["authorization_sha256"]}
                         and slice_id in reserved["authorization"]["execution_order"]
                         and checked["author_agent_id"] == repair_event.get("author_agent_id"),
                         "Slice review repair differs from the reserved failed check")
        rows = workflow.history(Path(contract).parent / repo, value)
        indexes = [index for index, row in enumerate(rows) if row[1] == Path(ready_path)]
        workflow.require(len(indexes) == 1 and rows[indexes[0]][2].get("slice_failed_check_reservation") == reserved["reference"]
                         and not any(row[2].get("slice_failed_check_reservation") == reserved["reference"]
                                     and row[2].get("slice_failed_check_recovery_path") for row in rows[:indexes[0] + 1]),
                         "Slice review repair failed-check reservation is no longer current")
        result = {"checkpoint": {"path": checkpoint_path, "sha256": checkpoint_sha},
                  "reservation": {"path": reserved["path"], "sha256": reserved["sha256"]}}
        workflow.require(recorded is None or recorded == result, "Integration repair observation changed")
        return result
    if recorded is None:
        reserved = (workflow.pending_slice_plan_gap(str(contract), repo) if plan_gap else
                    workflow.pending_slice_repo_recovery(str(contract), repo))
    else:
        workflow.require(isinstance(recorded, dict) and set(recorded) == {"checkpoint", "reservation"}
                         and isinstance(recorded["reservation"], dict), "Invalid integration repair observation")
        reference = recorded["reservation"]
        workflow.require(set(reference) == {"path", "sha256"}, "Invalid integration reservation reference")
        reserved = (workflow.verify_slice_plan_gap_reservation_historical(str(contract), repo, reference["path"],
                         reference["sha256"], str(ready_path)) if plan_gap else
                    workflow.verify_slice_repo_reservation_historical(str(contract), repo, reference["path"],
                                                                      reference["sha256"], str(ready_path)))
    workflow.require(reserved and reserved["record"]["authorization_path"] == checkpoint.get("authorization_path")
                     and reserved["record"]["authorization_sha256"] == checkpoint.get("authorization_sha256")
                     and (plan_gap or reserved["record"]["state_sha256"] == workflow.guarded_sha(ready_path, value))
                     and slice_id in reserved["authorization"]["execution_order"],
                     "Slice review repair differs from the reserved integration")
    result = {"checkpoint": {"path": checkpoint_path, "sha256": checkpoint_sha},
              "reservation": {"path": reserved["path"], "sha256": reserved["sha256"]}}
    workflow.require(recorded is None or recorded == result, "Integration repair observation changed")
    return result


def prompt_prefix(value, repo, slice_id, ready, task_path, schedule_sha256, metadata_sha256):
    payload = {"repo": repo, "slice_id": slice_id, "ready_state": ready, "task_path": str(task_path),
               "schedule_sha256": schedule_sha256, "run_metadata_sha256": metadata_sha256}
    return "Bound slice implementation inputs (JSON):\n" + json.dumps(payload, ensure_ascii=True, sort_keys=True) + "\n\n"


def initial_projection(contract_path, value, repo, events, initial, source, *, workflow):
    """Use the preserved non-Git inventory for paths outside the initial scope."""
    if source.get("head") is not None or not events:
        return initial, []
    first = events[0][2]
    inventory_path = first.get("non_git_inventory_path")
    if inventory_path is None:
        return initial, []
    workflow.guard_path(inventory_path, value)
    inventory_sha = workflow.guarded_sha(inventory_path, value)
    workflow.require(value.get("telemetry_policy", {}).get("non_git_inventory_required") is True
                     and first.get("non_git_inventory_sha256") == inventory_sha
                     and first.get("artifact_hashes", {}).get(inventory_path) == inventory_sha,
                     "Slice initial inventory binding changed")
    inventory = workflow.guarded_load(inventory_path, value)
    workflow.require(isinstance(inventory, dict) and inventory.get("run_id") == value["run_id"]
                     and inventory.get("repo") == repo and inventory.get("contract_sha256") == workflow.guarded_sha(contract_path, value),
                     "Slice initial inventory differs from the run")
    baseline = inventory.get("source")
    workflow.non_git_inventory.validate_manifest(baseline, state=workflow.state)
    workflow.require(baseline.get("repo_path") == source.get("repo_path") and baseline.get("head") is None,
                     "Slice initial inventory belongs to another repository")
    names = workflow.state.PathNames(source["repo_path"], workflow.repo_read_excludes(value, repo))
    initial_files = names.files(baseline["files"])
    files = {path: initial_files.get(names.key(path), workflow.state.MISSING) for path in source["files"]}
    payload = {"repo_path": source["repo_path"], "head": None, "files": files}
    return {**payload, "fingerprint": workflow.state.digest(payload)}, [inventory_path]


def observe(contract_path, value, repo, slice_id, *, workflow, allowed_touched=(), repair_state=None, partial_source=None,
            gate_failure=None):
    """Bind a ready repository and its already accepted slice contributions."""
    contract = Path(contract_path)
    schedule_path = value.get("slice_schedules", {}).get(repo, {}).get("path")
    schedule, plan = workflow.checked_slice_schedule(value, repo, schedule_path)
    item = next((entry for entry in schedule["slices"] if entry["id"] == slice_id), None)
    workflow.require(item is not None, "Unknown slice author scope")
    directory = contract.parent / repo
    repo_events = workflow.history(directory, value)
    workflow.require(repo_events, "Slice author requires repository history")
    repo_status = repo_events[-1][2].get("status")
    failed_review = (repo_status in {"implemented", "edited-unverified", "reviewed", "reviewed-with-findings"}
                     and repair_state is not None and gate_failure is None
                     and isinstance(repo_events[-1][2].get("slice_failed_check_reservation"), dict))
    integration = (repo_status in {"needs-fix", "gates-passed"} or failed_review) and repair_state is not None and gate_failure is None
    gap_gate = repo_status == "gates-passed" and repair_state is not None and gate_failure is not None
    failed_gate = (repo_status in {"implemented", "edited-unverified", "reviewed", "reviewed-with-findings"}
                   and repair_state is not None and gate_failure is not None
                   and isinstance(repo_events[-1][2].get("slice_failed_check_reservation"), dict))
    workflow.require(repo_status == "ready" or integration or gap_gate or failed_gate, "Slice author requires ready repository")
    workflow.validate_history(str(contract), repo)
    if gap_gate or failed_gate:
        reference = repo_events[-1][2].get("slice_gate_reservation", {})
        workflow.require(reference.get("slice_id") == slice_id and reference.get("slice_state_path") == str(repair_state)
                         and reference.get("path") == gate_failure.get("path")
                         and reference.get("sha256") == gate_failure.get("sha256"),
                         "Slice gate repair differs from the reserved plan-gap failure")
    ready_path, ready = repo_events[-1][1:]
    ready_sha = workflow.guarded_sha(ready_path, value)
    target_history = workflow.history(directory / "slices" / slice_id, value)
    workflow.require(gate_failure is None or repair_state is not None, "Gate failure requires a repair state")
    if repair_state is None:
        workflow.require(not target_history, "Slice implementation already started")
    else:
        expected_statuses = ({"needs-fix"} if gate_failure is None else
                             {"implemented", "edited-unverified", "accepted"} if gap_gate or failed_gate else {"implemented", "edited-unverified"})
        workflow.require(target_history and target_history[-1][2].get("status") in expected_statuses
                         and str(target_history[-1][1]) == str(repair_state), "Slice repair state changed")
        target_sha = workflow.guarded_sha(repair_state, value)
        repair_event = target_history[-1][2]
        integration_ref = (integration_context(contract, value, repo, slice_id, repair_event, ready_path, workflow=workflow)
                           if integration else None)
        if gate_failure is not None:
            workflow.require(isinstance(gate_failure, dict) and set(gate_failure) == {"path", "sha256"},
                             "Invalid slice gate failure reference")
            failure, checks = gate_components()
            saved = failure.verify_historical(contract, value, repo, slice_id, gate_failure["path"],
                                              gate_failure["sha256"], repair_state, workflow=workflow, checks=checks)
            if partial_source is None:
                dependency = saved.get("dependency_checkpoint")
                if dependency:
                    checkpoint = workflow.guarded_load(dependency["path"], value)
                    source = workflow.manifest(value, repo, checkpoint["start_manifest"])
                    workflow.fresh(value, repo, checkpoint["start_manifest"], sorted(source["files"]), repair_event.get("excludes", []))
                dependencies, exclusions = workflow.capture_policy(str(contract), repo)
                checked_scope = sorted(set(repair_event["touched"]) | set(dependencies))
                for failed_check in saved["failures"]:
                    workflow.fresh(value, repo, failed_check["source_path"], checked_scope, exclusions)
        if partial_source is None:
            scope = (sorted(workflow.event_manifest(value, repo, repair_event)["files"])
                     if integration or gap_gate else repair_event["touched"])
            workflow.fresh(value, repo, repair_event["source_manifest"], scope, repair_event.get("excludes", []))
        if gate_failure is None and partial_source is None and repair_event.get("pre_review_source_manifest"):
            initial_repo = repo_events[0][2]
            workflow.fresh(value, repo, repair_event["pre_review_source_manifest"],
                           sorted(set(repair_event["touched"]) | set(initial_repo.get("source_scope", []))),
                           initial_repo.get("excludes", []))
        allowed_touched = tuple(set(allowed_touched) | set(repair_event["touched"]))
    names = workflow.source_names(value, repo)
    workflow.require(all(workflow.in_scope(workflow.state.relative_path(path), item["write_scope"], names)
                         for path in allowed_touched), "Retry source is outside the slice write scope")
    scope = set(ready.get("scope", [])) | set(ready.get("source_scope", []))
    scope.update(workflow.slice_capture_paths(value, repo, item["write_scope"]))
    scope.update(allowed_touched)
    # Accepted siblings may have created paths that were absent from the
    # initial repository scope. Include those exact paths before capturing,
    # so their recorded versions can be checked for a later slice.
    for sibling in schedule["slices"]:
        identifier = sibling["id"]
        if identifier == slice_id:
            continue
        sibling_events = workflow.history(directory / "slices" / identifier, value)
        if sibling_events and sibling_events[-1][2].get("status") == "accepted":
            accepted_files = sibling_events[-1][2].get("accepted_files")
            workflow.require(isinstance(accepted_files, dict), "Accepted slice source is missing")
            scope.update(accepted_files)
    source = workflow.state.capture(value["repo_paths"][repo], sorted(scope), ready.get("excludes", []),
                                    workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
    marker = Path(value["repo_paths"][repo]) / ".git"
    is_git = workflow.guarded_exists(marker, value)
    ambient = (workflow.state.capture(value["repo_paths"][repo], [], ready.get("excludes", []),
                                       workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
               if is_git else None)
    initial = workflow.event_manifest(value, repo, ready)
    initial, _ = initial_projection(contract, value, repo, repo_events, initial, source, workflow=workflow)
    workflow.require(source.get("head") == initial.get("head"), "Slice author repository revision changed")
    observed = names.files(source["files"])
    if partial_source is not None:
        workflow.require(repair_state is not None and isinstance(partial_source, dict)
                         and partial_source.get("repo_path") == source.get("repo_path")
                         and partial_source.get("head") == source.get("head")
                         and isinstance(partial_source.get("files"), dict), "Invalid partial slice repair source")
        workflow.require(all(observed.get(key, workflow.state.MISSING) == content
                             for key, content in names.files(partial_source["files"]).items()),
                         "Partial slice repair changed after its recorded boundary")
    proven, accepted, slice_cache = {}, {}, {}
    for sibling in schedule["slices"]:
        identifier = sibling["id"]
        if identifier == slice_id:
            continue
        history = workflow.history(directory / "slices" / identifier, value)
        if not history or history[-1][2].get("status") != "accepted":
            continue
        workflow.audit_slice_history(str(contract), repo, identifier, strict=True, cache=slice_cache)
        state_path, event = history[-1][1:]
        state_sha = workflow.guarded_sha(state_path, value)
        for path, content in event["accepted_files"].items():
            workflow.require(workflow.in_scope(path, sibling["write_scope"], names), "Accepted slice path is out of scope")
            key = names.key(path)
            workflow.require(key not in proven or proven[key] == content, "Accepted slices have conflicting source")
            workflow.require(observed.get(key, workflow.state.MISSING) == content, "Accepted slice source changed")
            proven[key] = content
        accepted[identifier] = {"path": str(state_path), "sha256": state_sha}
    workflow.require(set(item["depends_on"]) <= set(accepted), "Slice predecessors are not accepted")
    changed = names.changed(initial, source)
    allowed = {names.key(workflow.state.relative_path(path)) for path in allowed_touched}
    workflow.require(all(workflow.in_scope(path, item["write_scope"], names) for path in allowed_touched),
                     "Retry source is outside the slice write scope")
    workflow.require(changed <= set(proven) | allowed,
                     "Unowned source changed before slice author: " + ", ".join(sorted(changed - set(proven) - allowed)))
    final_source = workflow.state.capture(value["repo_paths"][repo], sorted(scope), ready.get("excludes", []),
                                          workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
    workflow.require(final_source == source, "Source changed while preparing slice author")
    if ambient is not None:
        final_ambient = workflow.state.capture(value["repo_paths"][repo], [], ready.get("excludes", []),
                                               workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
        workflow.require(final_ambient == ambient, "Repository changed while preparing slice author")
    after = workflow.history(directory, value)
    workflow.require(after and after[-1][1] == ready_path and workflow.guarded_sha(ready_path, value) == ready_sha,
                     "Repository changed while preparing slice author")
    for identifier, ref in accepted.items():
        history = workflow.history(directory / "slices" / identifier, value)
        workflow.require(history and str(history[-1][1]) == ref["path"]
                         and workflow.guarded_sha(history[-1][1], value) == ref["sha256"],
                         "Accepted slice changed while preparing author")
    result = {"schema_version": 1, "repo": repo, "slice_id": slice_id,
            "contract_sha256": workflow.guarded_sha(contract, value), "schedule_sha256": plan["schedule_sha256"],
            "ready_state": {"path": str(ready_path), "sha256": ready_sha}, "accepted_slices": accepted,
            "scope_coverage": item["write_scope"], "manifest": source, "ambient_manifest": ambient}
    if repair_state is not None:
        workflow.require(workflow.history(directory / "slices" / slice_id, value)[-1][1] == target_history[-1][1]
                         and workflow.guarded_sha(target_history[-1][1], value) == target_sha,
                         "Slice repair state changed while preparing author")
        result["repair_state"] = {"path": str(repair_state), "sha256": target_sha}
    if gate_failure is not None:
        result["gate_failure"] = gate_failure
    if integration:
        result["integration_context"] = integration_ref
    return result


def project_base(observation, touched, *, workflow):
    """Project the start observation to the eventual touched scope without rereading edited files."""
    source = observation["manifest"]
    names = workflow.state.PathNames(source["repo_path"])
    start = names.files(source["files"])
    ambient = observation.get("ambient_manifest")
    files = dict(ambient["files"]) if ambient is not None else {}
    existing = names.files(files)
    for path in touched:
        key = names.key(workflow.state.relative_path(path))
        if key not in existing:
            files[path] = start.get(key, workflow.state.MISSING)
    payload = {"repo_path": source["repo_path"], "head": source["head"], "files": files}
    return {**payload, "fingerprint": workflow.state.digest(payload)}


def verify_historical(contract_path, value, repo, slice_id, observation, at, *, workflow, slice_cache=None, allowed_touched=(),
                      partial_source=None):
    """Replay the recorded starting source against the histories current at dispatch."""
    ready_ref = observation.get("ready_state") if isinstance(observation, dict) else None
    ready = (workflow.guarded_load(ready_ref["path"], value)
             if isinstance(observation, dict) and observation.get("gate_failure") is not None
             and isinstance(ready_ref, dict) and isinstance(ready_ref.get("path"), str) else {})
    gate_integration = (isinstance(ready, dict) and (ready.get("status") == "gates-passed" or
                        (ready.get("status") in {"implemented", "edited-unverified", "reviewed", "reviewed-with-findings"}
                         and isinstance(ready.get("slice_failed_check_reservation"), dict))))
    if isinstance(observation, dict) and (observation.get("integration_context") is not None or gate_integration):
        with workflow.historical_gate_boundary(slice_cache):
            return _verify_historical(contract_path, value, repo, slice_id, observation, at, workflow=workflow,
                                      slice_cache=slice_cache, allowed_touched=allowed_touched, partial_source=partial_source)
    return _verify_historical(contract_path, value, repo, slice_id, observation, at, workflow=workflow,
                              slice_cache=slice_cache, allowed_touched=allowed_touched, partial_source=partial_source)


def _verify_historical(contract_path, value, repo, slice_id, observation, at, *, workflow, slice_cache=None, allowed_touched=(),
                       partial_source=None):
    contract = Path(contract_path)
    expected_keys = {"schema_version", "repo", "slice_id", "contract_sha256", "schedule_sha256", "ready_state",
                     "accepted_slices", "scope_coverage", "manifest", "ambient_manifest"}
    repair = observation.get("repair_state") if isinstance(observation, dict) else None
    gate_failure = observation.get("gate_failure") if isinstance(observation, dict) else None
    integration_ref = observation.get("integration_context") if isinstance(observation, dict) else None
    workflow.require(isinstance(observation, dict) and set(observation) == expected_keys | ({"repair_state"} if repair is not None else set())
                     | ({"gate_failure"} if gate_failure is not None else set())
                     | ({"integration_context"} if integration_ref is not None else set())
                     and (gate_failure is None or repair is not None)
                     and (integration_ref is None or repair is not None and gate_failure is None)
                     and observation.get("schema_version") == 1 and observation.get("repo") == repo
                     and observation.get("slice_id") == slice_id
                     and observation.get("contract_sha256") == workflow.guarded_sha(contract, value),
                     "Invalid slice author source observation")
    declaration = value.get("slice_schedules", {}).get(repo, {})
    schedule, plan = workflow.checked_slice_schedule(value, repo, declaration.get("path"))
    item = next((entry for entry in schedule["slices"] if entry["id"] == slice_id), None)
    workflow.require(item is not None and observation.get("schedule_sha256") == plan["schedule_sha256"]
                     and observation.get("scope_coverage") == item["write_scope"],
                     "Slice author schedule differs from the observation")
    when = workflow.timestamp(at)
    directory = contract.parent / repo
    repo_events = workflow.history(directory, value)
    before = [(path, event) for _, path, event in repo_events if workflow.timestamp(event["at"]) <= when]
    expected_repo_status = {"ready", "gates-passed"} if gate_failure is not None else {"ready"}
    failed_gate = (gate_failure is not None and before and isinstance(before[-1][1].get("slice_failed_check_reservation"), dict)
                   and before[-1][1].get("status") in {"implemented", "edited-unverified", "reviewed", "reviewed-with-findings"})
    if failed_gate:
        expected_repo_status = {before[-1][1]["status"]}
    if integration_ref is not None:
        checkpoint = workflow.guarded_load(integration_ref["checkpoint"]["path"], value)
        authority = workflow.guarded_load(checkpoint["authorization_path"], value)
        if authority.get("kind") == "autonomous-slice-failed-check-v2":
            expected_repo_status = {"implemented", "edited-unverified", "reviewed", "reviewed-with-findings"}
        else:
            expected_repo_status = {"gates-passed"} if authority.get("kind") == "autonomous-slice-plan-gap-v1" else {"needs-fix"}
    workflow.require(before and before[-1][1].get("status") in expected_repo_status, "Slice author did not start at a valid repository state")
    ready_path, ready = before[-1]
    if failed_gate:
        gate = ready.get("slice_gate_reservation", {})
        workflow.require(isinstance(gate, dict) and isinstance(repair, dict) and isinstance(gate_failure, dict)
                         and gate.get("slice_id") == slice_id
                         and gate.get("slice_state_path") == repair.get("path")
                         and gate.get("slice_state_sha256") == repair.get("sha256")
                         and gate.get("path") == gate_failure.get("path")
                         and gate.get("sha256") == gate_failure.get("sha256"),
                         "Slice gate repair differs from the reserved failed-check failure")
    reference = {"path": str(ready_path), "sha256": workflow.guarded_sha(ready_path, value)}
    workflow.require(observation.get("ready_state") == reference, "Slice author ready state differs")
    snapshot = [row for row in workflow.history_snapshot(directory, value) if workflow.timestamp(row[2]["at"]) <= when]
    workflow.require(snapshot and snapshot[-1][1] == ready_path and snapshot[-1][3] == reference["sha256"],
                     "Slice author ready history changed")
    if integration_ref is not None or (gate_failure is not None and (ready.get("status") == "gates-passed" or failed_gate)):
        workflow.validate_history_historical(str(contract), repo, snapshot)
    else:
        workflow.validate_history(str(contract), repo, _snapshot=snapshot)
    source = observation.get("manifest")
    initial = workflow.event_manifest(value, repo, ready)
    workflow.require(isinstance(source, dict) and isinstance(source.get("files"), dict)
                     and set(source) == {"repo_path", "head", "files", "fingerprint"}
                     and source.get("fingerprint") == workflow.state.digest(
                         {key: source[key] for key in ("repo_path", "head", "files")})
                     and source.get("repo_path") == initial.get("repo_path") and source.get("head") == initial.get("head"),
                     "Invalid slice author starting manifest")
    names = workflow.source_names(value, repo)
    initial, inventory_paths = initial_projection(contract, value, repo, repo_events, initial, source, workflow=workflow)
    source_files = names.files(source["files"])
    workflow.require(names.keys(ready.get("scope", []) + ready.get("source_scope", [])) <= set(source_files),
                     "Slice author starting manifest omits repository scope")
    target_history = workflow.history(directory / "slices" / slice_id, value)
    prior_target = [(path, event) for _, path, event in target_history if workflow.timestamp(event["at"]) <= when]
    if repair is None:
        workflow.require(not prior_target, "Slice author started after its slice history")
    else:
        expected_statuses = ({"needs-fix"} if gate_failure is None else
                             {"implemented", "edited-unverified", "accepted"} if ready.get("status") == "gates-passed" or failed_gate
                             else {"implemented", "edited-unverified"})
        workflow.require(prior_target and prior_target[-1][1].get("status") in expected_statuses
                         and repair == {"path": str(prior_target[-1][0]),
                                        "sha256": workflow.guarded_sha(prior_target[-1][0], value)},
                         "Slice repair source does not bind the preceding review")
        target = prior_target[-1][1]
        if integration_ref is not None:
            integration_context(contract, value, repo, slice_id, target, ready_path, workflow=workflow, recorded=integration_ref)
        recorded = workflow.event_manifest(value, repo, target)
        recorded_files = names.files(recorded["files"])
        partial_keys = set()
        if partial_source is not None:
            workflow.require(isinstance(partial_source, dict) and isinstance(partial_source.get("files"), dict)
                             and partial_source.get("repo_path") == source.get("repo_path")
                             and partial_source.get("head") == source.get("head"), "Invalid partial repair source")
            partial_files = names.files(partial_source["files"])
            partial_keys = set(partial_files)
            workflow.require(all(source_files.get(key, workflow.state.MISSING) == content
                                 for key, content in partial_files.items()), "Partial repair source differs")
        integration_files = {}
        if failed_gate:
            gate_record = workflow.guarded_load(gate_failure["path"], value)
            dependency = gate_record.get("dependency_checkpoint")
            checkpoint_path = dependency["path"] if dependency else target.get("integration_path")
            workflow.require(isinstance(checkpoint_path, str), "Failed-check gate source lacks its checkpoint")
            checkpoint = workflow.guarded_load(checkpoint_path, value)
            integration_files = names.files(workflow.manifest(value, repo, checkpoint["start_manifest"])["files"])
        target_keys = names.keys(target.get("touched", []))
        workflow.require(all(key in partial_keys or source_files.get(key, workflow.state.MISSING) == content
                             or (key not in target_keys and key in integration_files
                                 and source_files.get(key, workflow.state.MISSING) == integration_files[key])
                             for key, content in recorded_files.items()), "Slice repair source differs from review")
        if gate_failure is None and target.get("pre_review_source_manifest"):
            checked = workflow.guarded_load(target["pre_review_source_manifest"], value)
            workflow.require(isinstance(checked, dict) and isinstance(checked.get("files"), dict)
                             and checked.get("repo_path") == source.get("repo_path")
                             and checked.get("head") == source.get("head")
                             and checked.get("fingerprint") == workflow.state.digest(
                                 {key: checked[key] for key in ("repo_path", "head", "files")})
                             and all(key in partial_keys or source_files.get(key, workflow.state.MISSING) == content
                                     for key, content in names.files(checked["files"]).items()),
                             "Slice repair dependencies differ from review")
        allowed_touched = tuple(set(allowed_touched) | set(target["touched"]))
    ambient = observation.get("ambient_manifest")
    workflow.require(initial.get("head") is None or ambient is not None,
                     "Slice author Git observation lacks its ambient manifest")
    if ambient is not None:
        workflow.require(isinstance(ambient, dict) and set(ambient) == {"repo_path", "head", "files", "fingerprint"}
                         and isinstance(ambient.get("files"), dict) and ambient.get("repo_path") == source["repo_path"]
                         and ambient.get("head") == source["head"] and ambient.get("fingerprint") == workflow.state.digest(
                             {key: ambient[key] for key in ("repo_path", "head", "files")}),
                         "Invalid slice author ambient manifest")
        ambient_files = names.files(ambient["files"])
        workflow.require(all(source_files.get(key, workflow.state.MISSING) == content
                             for key, content in ambient_files.items()), "Slice author ambient source differs")
    proven, accepted = {}, {}
    if slice_cache is None:
        slice_cache = {}
    sealed = [str(ready_path), *inventory_paths]
    if repair is not None:
        sealed.append(repair["path"])
    if integration_ref is not None:
        sealed.extend((integration_ref["checkpoint"]["path"], integration_ref["reservation"]["path"]))
    if gate_failure is not None:
        workflow.require(isinstance(gate_failure, dict) and set(gate_failure) == {"path", "sha256"},
                         "Invalid slice gate failure reference")
        failure, checks = gate_components()
        bound = failure.verify_historical(contract, value, repo, slice_id, gate_failure["path"],
                                          gate_failure["sha256"], repair["path"], workflow=workflow, checks=checks)
        workflow.require(workflow.timestamp(workflow.guarded_load(
            contract.parent / "telemetry" / (bound["phase_id"] + "-end.json"), value)["at"]) <= when,
            "Slice gate failure was observed after the author started")
        sealed.extend([gate_failure["path"], *bound["artifact_hashes"]])
    for sibling in schedule["slices"]:
        identifier = sibling["id"]
        if identifier == slice_id:
            continue
        history = workflow.history(directory / "slices" / identifier, value)
        prior = [(path, event) for _, path, event in history if workflow.timestamp(event["at"]) <= when]
        if not prior or prior[-1][1].get("status") != "accepted":
            continue
        state_path, event = prior[-1]
        historical = getattr(workflow, "historical_gate_boundary_active", lambda: False)()
        options = {"upto_state": str(state_path)} if historical else {}
        workflow.audit_slice_history(str(contract), repo, identifier, strict=True, cache=slice_cache, **options)
        accepted[identifier] = {"path": str(state_path), "sha256": workflow.guarded_sha(state_path, value)}
        for path, content in event["accepted_files"].items():
            workflow.require(workflow.in_scope(path, sibling["write_scope"], names), "Accepted slice path is out of scope")
            key = names.key(path)
            workflow.require(key not in proven or proven[key] == content, "Accepted slices have conflicting source")
            workflow.require(source_files.get(key, workflow.state.MISSING) == content, "Slice author accepted source differs")
            proven[key] = content
        sealed.append(str(state_path))
    workflow.require(observation.get("accepted_slices") == accepted and set(item["depends_on"]) <= set(accepted),
                     "Slice author accepted dependencies differ")
    changed = names.changed(initial, source)
    allowed = {names.key(workflow.state.relative_path(path)) for path in allowed_touched}
    workflow.require(all(workflow.in_scope(path, item["write_scope"], names) for path in allowed_touched),
                     "Retry source is outside the slice write scope")
    workflow.require(changed <= set(proven) | allowed, "Unowned source changed before slice author")
    return sorted(set(sealed))


def current_accepted_keys(contract_path, value, repo, slice_id, observation, at, current, *, workflow, allowed_touched=(),
                          partial_source=None):
    """Return only sibling changes still matching their phase-start accepted versions."""
    verify_historical(contract_path, value, repo, slice_id, observation, at, workflow=workflow,
                      allowed_touched=allowed_touched, partial_source=partial_source)
    contract = Path(contract_path)
    names = workflow.source_names(value, repo)
    current_files = names.files(current["files"])
    accepted = set()
    for identifier, ref in observation["accepted_slices"].items():
        events = workflow.history(contract.parent / repo / "slices" / identifier, value)
        workflow.require(events and str(events[-1][1]) == ref["path"]
                         and workflow.guarded_sha(events[-1][1], value) == ref["sha256"]
                         and events[-1][2].get("status") == "accepted", "Accepted sibling state changed")
        for path, content in events[-1][2]["accepted_files"].items():
            key = names.key(path)
            workflow.require(current_files.get(key, workflow.state.MISSING) == content,
                             "Accepted sibling source changed")
            accepted.add(key)
    return accepted
