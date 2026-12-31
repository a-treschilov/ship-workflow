"""Assemble reaccepted slices after a checker identified plan gaps."""

import importlib.util
from contextlib import ExitStack
import os
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_plan_gap_recovery_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def dependency_gate_repaired(rows, checkpoint_path):
    """Only a recorded gate or review repair can add a dependent slice's edits."""
    return any(event.get("status") == "edited-unverified" and event.get("action") in {"gate-fix", "review-fix"}
               and event.get("integration_path") == checkpoint_path for _, _, event in rows)


def prepare(contract_path, repo, authorization_path, authorization_sha, final, *, workflow, failed_check=False):
    """Derive recovery from actual reaccepted slices without certifying the checker gaps."""
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    auth = (load("slice_failed_check_authorization").verify_historical(contract, repo, authorization_path, authorization_sha)
            if failed_check else load("slice_plan_gap_authorization").verify_historical(
                contract, repo, authorization_path, authorization_sha, workflow=workflow))
    events = workflow.history(contract.parent / repo, value)
    workflow.require(events and (failed_check or events[-1][2].get("status") == "gates-passed"),
                     "Slice recovery repository state changed")
    reserved = (load("slice_failed_check_reservation").pending(contract, repo) if failed_check else
                load("slice_plan_gap_reservation").pending(contract, repo, workflow=workflow))
    reference = (reserved["reference"] if failed_check and reserved else
                 {"path": reserved["record"]["authorization_path"], "sha256": reserved["record"]["authorization_sha256"]}
                 if reserved else None)
    workflow.require(reserved and reference == {"path": str(authorization_path), "sha256": authorization_sha},
                     "Slice plan-gap recovery lacks its reserved pass")
    original = workflow.manifest(value, repo, auth["start_manifest_path"])
    workflow.require(workflow.guarded_sha(auth["start_manifest_path"], value) == auth["start_manifest_sha256"]
                     and original.get("repo_path") == final.get("repo_path") and original.get("head") == final.get("head"),
                     "Slice plan-gap recovery source identity changed")
    names = workflow.source_names(value, repo)
    final_files = names.files(final["files"])
    edited = set(auth["write_scopes"])
    selected = set(auth["execution_order"])
    workflow.require(edited <= selected and set(auth["recertify_slices"]) == selected - edited,
                     "Slice plan-gap execution set differs from its authority")
    bindings, owned = {}, set()
    for identifier, original_ref in auth["starting_slices"].items():
        history = workflow.history(contract.parent / repo / "slices" / identifier, value)
        workflow.require(history and history[-1][2].get("status") == "accepted", "Plan-gap slice has not been accepted")
        path, event = history[-1][1:]
        digest = workflow.guarded_sha(path, value)
        workflow.audit_slice_history(str(contract), repo, identifier, strict=True)
        if identifier in selected:
            workflow.require(digest != original_ref["state_sha256"] and isinstance(event.get("integration_path"), str),
                             "Plan-gap slice was not reaccepted")
            checkpoint_path = event["integration_path"]
            checkpoint_sha = workflow.guarded_sha(checkpoint_path, value)
            checkpoint = load("slice_failed_check_checkpoint" if failed_check else "slice_plan_gap_checkpoint").verify_historical(contract, repo, identifier, checkpoint_path,
                checkpoint_sha, workflow=workflow)
            workflow.require(checkpoint["authorization_path"] == str(authorization_path)
                             and checkpoint["authorization_sha256"] == authorization_sha
                             and checkpoint["previous_state_path"] == original_ref["state_path"]
                             and checkpoint["previous_state_sha256"] == original_ref["state_sha256"],
                             "Reaccepted plan-gap slice has a foreign checkpoint")
            binding = {"previous_state": {"path": original_ref["state_path"], "sha256": original_ref["state_sha256"]},
                       "checkpoint": {"path": checkpoint_path, "sha256": checkpoint_sha},
                       "accepted_state": {"path": str(path), "sha256": digest}}
        else:
            workflow.require(str(path) == original_ref["state_path"] and digest == original_ref["state_sha256"],
                             "Unselected plan-gap slice changed")
            binding = {"accepted_state": {"path": str(path), "sha256": digest}}
        accepted = workflow.manifest(value, repo, event["source_manifest"])
        accepted_files = names.files(accepted["files"])
        workflow.require(all(final_files.get(key, workflow.state.MISSING) == accepted_files.get(key, workflow.state.MISSING)
                             for key in names.keys(event["touched"])), "Plan-gap final source differs from an accepted slice")
        if identifier in edited or (identifier in selected and dependency_gate_repaired(history, event.get("integration_path"))):
            owned.update(names.keys(event["touched"]))
        bindings[identifier] = binding
    changed = names.changed(original, final, missing=workflow.state.MISSING)
    workflow.require(changed <= owned, "Plan-gap recovery contains changes outside reaccepted contributing slices")
    authority = ({"attribution": {"path": auth["attribution_path"], "sha256": auth["attribution_sha256"]},
                  "failed_phase": auth["failed_phase"]} if failed_check else
                 {"assessment": {"path": auth["assessment_path"], "sha256": auth["assessment_sha256"]},
                  "criterion_slices": auth["criterion_slices"]})
    return {"authorization": {"path": str(authorization_path), "sha256": authorization_sha},
            "reservation": {"path": reserved["path"], "sha256": reserved["sha256"]},
            **authority, "slices": bindings, "changed_paths": sorted(changed)}


def advance(project_root, contract_path, repo, authorization_path, authorization_sha, *, workflow, journal, helper,
            failed_check=False):
    """Publish a new slice gate and one unverified plan-gap transition."""
    project, contract = Path(project_root), Path(contract_path)
    value = workflow.contract(str(contract))
    auth = (load("slice_failed_check_authorization").verify_historical(contract, repo, authorization_path, authorization_sha)
            if failed_check else load("slice_plan_gap_authorization").verify_historical(
                contract, repo, authorization_path, authorization_sha, workflow=workflow))
    field = "slice_failed_check_recovery_path" if failed_check else "slice_plan_gap_recovery_path"
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    deadline = journal.autonomous_deadline(str(contract))
    with ExitStack() as stack:
        for descriptor in journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None):
            stack.callback(os.close, descriptor)
        events = workflow.history(contract.parent / repo, value)
        if events and events[-1][2].get("status") == "edited-unverified" and events[-1][2].get(field):
            state_path, completed = events[-1][1:]
            saved = workflow.guarded_load(completed[field], value)
            workflow.require(saved.get("authorization") == {"path": str(authorization_path), "sha256": authorization_sha},
                             "Existing plan-gap recovery belongs to another assessment")
            workflow.validate_history(str(contract), repo)
            scope = sorted(set(completed.get("scope", [])) | set(completed.get("source_scope", [])))
            workflow.fresh(value, repo, completed["source_manifest"], scope, completed.get("excludes", []))
            return {"status": "edited-unverified", "state_path": str(state_path),
                    "recovery_path": completed[field]}
        reserved = (load("slice_failed_check_reservation").pending(contract, repo) if failed_check else
                    load("slice_plan_gap_reservation").pending(contract, repo, workflow=workflow))
        reference = (reserved["reference"] if failed_check and reserved else
                     {"path": reserved["record"]["authorization_path"], "sha256": reserved["record"]["authorization_sha256"]}
                     if reserved else None)
        workflow.require(events and reserved and reference == {"path": str(authorization_path), "sha256": authorization_sha},
                         "Plan-gap repository state changed")
        previous = events[-1][2]
        histories = {identifier: workflow.history(contract.parent / repo / "slices" / identifier, value)
                     for identifier in auth["starting_slices"]}
        workflow.require(all(rows and rows[-1][2].get("status") == "accepted" for rows in histories.values()),
                         "Plan-gap slices must all be reaccepted")
        touched = {path for rows in histories.values() for path in rows[-1][2]["touched"]}
        scope = sorted(touched | set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
        captured = workflow.state.capture(value["repo_paths"][repo], scope, previous.get("excludes", []),
                                           workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
        selected = prepare(contract, repo, authorization_path, authorization_sha, captured, workflow=workflow,
                           failed_check=failed_check)
        directory = contract.parent / repo / ("failed-check-recoveries" if failed_check else "plan-gap-recoveries") / auth["previous_state_sha256"]
        source, gate, scope_path, recovery_path, request_path = (directory / name for name in (
            "source.json", "slice-gate.json", "scope.json", "recovery.json", "transition-request.json"))
        for path in (directory, source, gate, scope_path, recovery_path, request_path):
            workflow.guard_path(path, value)
        with workflow.state.open_directory(directory, create=True):
            pass
        def publish(path, record):
            try:
                journal.publish(path, record, policy_contract=str(contract))
            except FileExistsError:
                workflow.require(workflow.guarded_load(path, value) == record, "Existing plan-gap recovery artifact differs")
        publish(source, captured)
        expected_gate = workflow.prepare_slice_gate(str(contract), repo, value["slice_schedules"][repo]["path"],
                                                     events[0][2]["source_manifest"], str(source))
        publish(gate, expected_gate)
        expanded_scope = sorted(set(previous.get("scope", [])) | touched)
        record = {"schema_version": workflow.VERSION, "kind": ("autonomous-slice-failed-check-recovery-v1" if failed_check else "autonomous-slice-plan-gap-recovery-v1"),
                  "run_id": value["run_id"], "repo": repo,
                  "previous_state": {"path": str(events[-1][1]), "sha256": workflow.guarded_sha(events[-1][1], value)},
                  "slice_gate": {"path": str(gate), "sha256": workflow.guarded_sha(gate, value)}, **selected}
        if expanded_scope != previous.get("scope", []):
            publish(scope_path, expanded_scope)
            record["scope"] = {"path": str(scope_path), "sha256": workflow.guarded_sha(scope_path, value)}
        publish(recovery_path, record)
        transition = {"status": "edited-unverified", "action": "gate-fix" if failed_check else "plan-gap",
                      "source_manifest": str(source), field: str(recovery_path)}
        if "scope" in record:
            transition["scope_path"] = str(scope_path)
        publish(request_path, transition)
        out = contract.parent / repo / ("state-" + str(len(events) + 1) + ".json")
        helper(project, "transition", "--contract", contract, "--repo", repo, "--file", request_path, "--out", out)
        return {"status": "edited-unverified", "state_path": str(out), "recovery_path": str(recovery_path)}


def verify(contract_path, value, repo, events, recovery_path, source_path, final, historical_seals=None, *,
           verified=None, workflow, failed_check=False):
    """Replay the reaccepted slice gate and preserve the original unmet assessment."""
    contract = Path(contract_path)
    run = workflow.guarded_resolve(contract.parent.absolute(), value)
    workflow.require(events and (failed_check or events[-1][2].get("status") == "gates-passed")
                     and repo in value.get("slice_schedules", {}),
                     "Slice plan-gap recovery requires passed gates")
    previous_path, previous = events[-1][1:]
    path = workflow.guarded_resolve(Path(recovery_path).absolute(), value)
    workflow.require(path.is_relative_to(run), "Slice plan-gap recovery must be run-local")
    record = workflow.guarded_load(path, value)
    required = {"schema_version", "kind", "run_id", "repo", "previous_state", "slice_gate", "authorization",
                "reservation", "slices", "changed_paths"} | ({"attribution", "failed_phase"} if failed_check else
                                                               {"assessment", "criterion_slices"})
    expected_kind = "autonomous-slice-failed-check-recovery-v1" if failed_check else "autonomous-slice-plan-gap-recovery-v1"
    workflow.require(isinstance(record, dict) and set(record) in (required, required | {"scope"})
                     and record.get("schema_version") == workflow.VERSION and record.get("kind") == expected_kind
                     and record.get("run_id") == value["run_id"] and record.get("repo") == repo,
                     "Invalid slice plan-gap recovery")
    refs = {key: workflow.recovery_reference(run, record[key], key, value)
            for key in ("previous_state", "slice_gate", "authorization", "reservation",
                        "attribution" if failed_check else "assessment")}
    workflow.require(refs["previous_state"] == str(previous_path), "Plan-gap recovery predecessor changed")
    slice_cache = workflow.historical_slice_cache()
    if slice_cache is None:
        slice_cache = {}
    auth = (load("slice_failed_check_authorization").verify_historical(contract, repo, refs["authorization"],
                record["authorization"]["sha256"]) if failed_check else
            load("slice_plan_gap_authorization").verify_historical(contract, repo, refs["authorization"],
                record["authorization"]["sha256"], workflow=workflow, slice_cache=slice_cache))
    reservation = (load("slice_failed_check_reservation").verify_historical(contract, repo, refs["reservation"],
                       record["reservation"]["sha256"]) if failed_check else
                   load("slice_plan_gap_reservation").pending(contract, repo, workflow=workflow, events=events))
    workflow.require(reservation and reservation["path"] == refs["reservation"]
                     and reservation["sha256"] == record["reservation"]["sha256"],
                     "Plan-gap recovery reservation changed")
    if failed_check:
        workflow.require(reservation["reference"] == record["authorization"]
                         and previous.get("slice_failed_check_reservation") == reservation["reference"]
                         and auth["attribution_path"] == refs["attribution"]
                         and auth["attribution_sha256"] == record["attribution"]["sha256"]
                         and record["failed_phase"] == auth["failed_phase"], "Failed-check recovery authority changed")
    else:
        workflow.require(reservation["record"]["authorization_path"] == refs["authorization"]
                         and reservation["record"]["authorization_sha256"] == record["authorization"]["sha256"]
                         and auth["previous_state_path"] == reservation["record"]["state_path"]
                         and auth["assessment_path"] == refs["assessment"]
                         and auth["assessment_sha256"] == record["assessment"]["sha256"]
                         and record["criterion_slices"] == auth["criterion_slices"], "Plan-gap recovery authority changed")
    declaration = value["slice_schedules"][repo]
    schedule_path = declaration["path"]
    schedule, plan = workflow.checked_slice_schedule(value, repo, schedule_path)
    items = {item["id"]: item for item in schedule["slices"]}
    old_gate = workflow.guarded_load(previous["slice_gate_path"], value)
    gate = workflow.guarded_load(refs["slice_gate"], value)
    for candidate in (old_gate, gate):
        workflow.bound(value, repo, candidate)
        workflow.require(candidate.get("schedule_sha256") == plan["schedule_sha256"]
                         and isinstance(candidate.get("artifact_hashes"), dict), "Invalid plan-gap slice gate")
        workflow.check_seals(candidate["artifact_hashes"], value, verified=verified)
    workflow.require(previous.get("artifact_hashes", {}).get(previous["slice_gate_path"])
                     == workflow.guarded_sha(previous["slice_gate_path"], value)
                     and gate.get("source_fingerprint") == final["fingerprint"]
                     and gate["artifact_hashes"].get(str(source_path)) == workflow.guarded_sha(source_path, value)
                     and gate["artifact_hashes"].get(str(previous_path)) == workflow.guarded_sha(previous_path, value),
                     "Plan-gap slice gate is stale")
    histories = {identifier: workflow.history(contract.parent / repo / "slices" / identifier, value) for identifier in items}
    originals = workflow.gate_slice_histories(value, repo, old_gate, histories, verified=verified)
    current = workflow.gate_slice_histories(value, repo, gate, histories, verified=verified)
    if historical_seals is None:
        workflow.require(all(len(current[identifier]) == len(rows) for identifier, rows in histories.items()),
                         "Plan-gap slice gate is stale for current slice states")
        expected = workflow.prepare_slice_gate(str(contract), repo, schedule_path, events[0][2]["initial_manifest"], source_path)
        workflow.require(gate == expected, "Plan-gap slice gate differs from current acceptance")
    bindings = record["slices"]
    workflow.require(isinstance(bindings, dict) and set(bindings) == set(items) == set(auth["starting_slices"]),
                     "Plan-gap recovery slice bindings differ")
    selected, edited = set(auth["execution_order"]), set(auth["write_scopes"])
    workflow.require(edited <= selected and set(auth["recertify_slices"]) == selected - edited,
                     "Plan-gap recovery execution set differs")
    names = workflow.source_names(value, repo)
    before = workflow.manifest(value, repo, auth["start_manifest_path"])
    final_files = names.files(final["files"])
    owned, seals = set(), [str(path), *refs.values(), previous["slice_gate_path"], schedule_path, auth["start_manifest_path"]]
    all_touched = set()
    for identifier, item in items.items():
        old_path, old = originals[identifier][-1][1:]
        accepted_path, accepted = current[identifier][-1][1:]
        old_ref = auth["starting_slices"][identifier]
        workflow.require(str(old_path) == old_ref["state_path"] and workflow.guarded_sha(old_path, value) == old_ref["state_sha256"]
                         and old.get("status") == accepted.get("status") == "accepted", "Plan-gap accepted slice changed")
        if identifier in selected:
            binding = bindings[identifier]
            workflow.require(isinstance(binding, dict) and set(binding) == {"previous_state", "checkpoint", "accepted_state"},
                             "Invalid plan-gap selected slice binding")
            old_ref_path = workflow.recovery_reference(run, binding["previous_state"], "previous slice", value)
            accepted_ref = workflow.recovery_reference(run, binding["accepted_state"], "accepted slice", value)
            checkpoint_path = workflow.recovery_reference(run, binding["checkpoint"], "plan-gap checkpoint", value)
            workflow.require(old_ref_path == str(old_path) and accepted_ref == str(accepted_path)
                             and str(accepted_path) != str(old_path), "Plan-gap slice was not reaccepted")
            checkpoint = load("slice_failed_check_checkpoint" if failed_check else "slice_plan_gap_checkpoint").verify_historical(contract, repo, identifier, checkpoint_path,
                binding["checkpoint"]["sha256"], workflow=workflow, slice_cache=slice_cache)
            workflow.require(checkpoint["authorization_path"] == refs["authorization"]
                             and checkpoint["authorization_sha256"] == record["authorization"]["sha256"]
                             and checkpoint["previous_state_path"] == str(old_path)
                             and accepted.get("integration_path") == checkpoint_path,
                             "Plan-gap slice checkpoint differs from its authority")
            seals.extend((old_ref_path, accepted_ref, checkpoint_path))
        else:
            workflow.require(bindings[identifier] == {"accepted_state": {"path": str(old_path), "sha256": old_ref["state_sha256"]}}
                             and str(accepted_path) == str(old_path), "Unselected plan-gap slice changed")
        audited = workflow.audit_slice_history(str(contract), repo, identifier, strict=True, upto_state=str(accepted_path), cache=slice_cache)
        workflow.require(audited["state_sha256"] == workflow.guarded_sha(accepted_path, value), "Plan-gap slice audit differs")
        accepted_source = workflow.manifest(value, repo, accepted["source_manifest"])
        accepted_files = names.files(accepted_source["files"])
        workflow.require(all(final_files.get(key, workflow.state.MISSING) == accepted_files.get(key, workflow.state.MISSING)
                             for key in names.keys(accepted["touched"])), "Plan-gap final source differs from an accepted slice")
        all_touched.update(accepted["touched"])
        if identifier in edited or (identifier in selected and dependency_gate_repaired(current[identifier], accepted.get("integration_path"))):
            owned.update(names.keys(accepted["touched"]))
    changed = names.changed(before, final, missing=workflow.state.MISSING)
    workflow.require(changed <= owned and record["changed_paths"] == sorted(changed),
                     "Plan-gap recovery contains unowned changes")
    if "scope" in record:
        refs["scope"] = workflow.recovery_reference(run, record["scope"], "plan-gap scope", value)
        expanded = workflow.guarded_load(refs["scope"], value)
        workflow.require(expanded == sorted(set(previous["scope"]) | all_touched) and expanded != previous["scope"],
                         "Plan-gap recovery scope differs from accepted slices")
        seals.append(refs["scope"])
    else:
        workflow.require(set(all_touched) <= set(previous["scope"]), "Plan-gap recovery omitted its expanded scope")
    return refs, sorted(set(seals))
