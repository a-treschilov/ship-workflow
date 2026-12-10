"""Classify retries of a slice author without losing a real handoff."""

import importlib.util
import json
from pathlib import Path
import re


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_plan_gap_retry_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def identifier(checkpoint_sha, attempt):
    if (not isinstance(checkpoint_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", checkpoint_sha)
            or type(attempt) is not int or attempt < 0):
        raise ValueError("Invalid slice plan-gap retry identity")
    return "auto-slice-plan-gap-" + checkpoint_sha + ("-retry-" + str(attempt) if attempt else "")


def attempt_number(phase_id, checkpoint_sha):
    base = identifier(checkpoint_sha, 0)
    if phase_id == base:
        return 0
    match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", phase_id or "")
    if match is None:
        raise ValueError("Slice plan-gap phase differs from its checkpoint")
    return int(match.group(1))


def reconciliation_marker(paths):
    return "SLICE_PLAN_GAP_RECONCILE=" + json.dumps(sorted(paths), ensure_ascii=True, separators=(",", ":"))


def boundary_path(contract, phase_id, value, *, workflow):
    marker, *_ = load("slice_plan_gap_preintent").paths(contract, phase_id)
    workflow.guard_path(marker, value)
    journal = load("operation_journal")
    with journal.open_directory(marker.parent) as directory:
        retired = journal.exists_at(directory, marker.name)
    return marker if retired else Path(contract).parent / "telemetry" / (phase_id + "-end.json")


def failure_category(observation, operations, phase_id, reconciliation, evidence):
    """Count technical failures separately from a completed handoff needing scope reconciliation."""
    agent = load("agent_operation")
    common = load("agent_repair_retry")
    status = observation.get("status") if isinstance(observation, dict) else None
    technical = common.observed_failure(observation, operations, phase_id, agent_operation=agent,
        allow_unobserved_session=status in {"process-failed", "invalid-result", "incomplete-result"})
    if technical is not None:
        return "technical"
    author = observation.get("agent") if isinstance(observation, dict) else None
    if reconciliation is not None and isinstance(author, dict) and author.get("status") == "completed":
        try:
            response = load("agent_slice_gate_result")
            handoff = response.decode(author.get("result"))
            if handoff.get("status") == "done":
                response.handoff_paths(handoff, evidence)
                return "scope-reconciliation"
        except (ValueError, KeyError, TypeError):
            pass
    return None


def budget(categories, technical_limit, scope_limit):
    """Account independently for recorded failures, preserving both original limits."""
    if (not isinstance(categories, list) or type(technical_limit) is not int or technical_limit < 0
            or type(scope_limit) is not int or scope_limit < 0
            or any(not isinstance(item, str) or item not in {"technical", "scope-reconciliation"} for item in categories)):
        raise ValueError("Invalid slice plan-gap retry budget")
    technical = categories.count("technical")
    scope = categories.count("scope-reconciliation")
    if technical > technical_limit or scope > scope_limit:
        raise ValueError("Slice plan-gap retry category budget exceeded")
    return {"technical_used": technical, "technical_remaining": technical_limit - technical,
            "scope_used": scope, "scope_remaining": scope_limit - scope}


def validate_chain(contract_path, value, repo, slice_id, checkpoint_path, checkpoint_sha, saved, count, at, *, workflow):
    """Replay earlier failed operations and their independently accounted changes."""
    contract, root = Path(contract_path), Path(contract_path).parent
    technical_limit = value.get("autonomy", {}).get("technical_retries")
    scope_limit = value.get("autonomy", {}).get("scope_reconciliation_retries", 0)
    workflow.require(type(technical_limit) is int and technical_limit >= 0 and type(scope_limit) is int and scope_limit >= 0
                     and type(count) is int and 0 <= count <= technical_limit + scope_limit + 1,
                     "Invalid slice plan-gap retry count")
    workflow.require(workflow.guarded_sha(checkpoint_path, value) == checkpoint_sha,
                     "Slice plan-gap retry checkpoint changed")
    auth = load("slice_plan_gap_authorization").verify_historical(contract, repo, saved["authorization_path"],
                                                                   saved["authorization_sha256"], workflow=workflow)
    reserved = load("slice_plan_gap_reservation").verify_historical(contract, repo, saved["reservation_path"],
        saved["reservation_sha256"], auth["previous_state_path"], workflow=workflow)
    workflow.require(reserved["record"]["authorization_path"] == saved["authorization_path"]
                     and reserved["record"]["authorization_sha256"] == saved["authorization_sha256"],
                     "Slice plan-gap retry reservation differs")
    initial = workflow.manifest(value, repo, saved["start_manifest"])
    names = workflow.source_names(value, repo)
    operations = root / "operations"
    agent = load("agent_operation")
    scope = load("slice_repo_scope_reconciliation")
    git = load("git_slice_inventory")
    journal_proof = load("slice_plan_gap_journal")
    reconciliation = load("slice_plan_gap_reconciliation")
    adoption = load("slice_adoption_proof")
    common = load("agent_repair_retry")
    slice_history = workflow.history(root / repo / "slices" / slice_id, value)
    workflow.require(slice_history and isinstance(slice_history[0][2].get("implementation_phase_id"), str),
                     "Slice plan-gap retry lacks its original author")
    original_operation = agent.load_task(operations, slice_history[0][2]["implementation_phase_id"], check_live_role=False)
    assessment = workflow.guarded_load(auth["assessment_path"], value)
    previous_source, previous_time, previous_full = initial, workflow.timestamp(saved["at"]), None
    boundaries, sealed, categories = {}, [], []
    reconciled, recognized, expected_states = set(), set(), {}
    for number in range(count):
        pending_before = sorted(names.keys(reconciled) - names.keys(recognized))
        phase_id = identifier(checkpoint_sha, number)
        start_path, end_path = root / "telemetry" / (phase_id + "-start.json"), root / "telemetry" / (phase_id + "-end.json")
        start = workflow.guarded_load(start_path, value)
        identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo, "slice_id": slice_id,
                    "phase_id": phase_id, "phase": "review-fix", "action": "integration-fix",
                    "previous_state_path": saved["previous_state_path"], "previous_state_sha256": saved["previous_state_sha256"],
                    "integration_checkpoint_path": str(checkpoint_path), "integration_checkpoint_sha256": checkpoint_sha}
        observation = {"path": str(checkpoint_path), "sha256": checkpoint_sha, "author_agent_id": saved["author_agent_id"],
                       "previous_state_path": saved["previous_state_path"], "previous_state_sha256": saved["previous_state_sha256"],
                       "start_manifest": saved["start_manifest"], "start_manifest_sha256": saved["start_manifest_sha256"],
                       "authorization_path": saved["authorization_path"], "authorization_sha256": saved["authorization_sha256"],
                       "reservation_path": saved["reservation_path"], "reservation_sha256": saved["reservation_sha256"]}
        preintent = load("slice_plan_gap_preintent")
        marker, *_ = preintent.paths(contract, phase_id)
        workflow.guard_path(marker, value)
        with agent.operation_journal.open_directory(operations) as directory:
            retired = agent.operation_journal.exists_at(directory, marker.name)
        if retired:
            retired_paths = preintent.validate(contract, value, repo, slice_id, phase_id, checkpoint_path, checkpoint_sha,
                workflow=workflow, journal=agent.operation_journal, agent=agent, live=False)
            decision = workflow.guarded_load(marker, value)
            workflow.require(isinstance(start, dict) and all(start.get(key) == item for key, item in identity.items())
                and start.get("event") == "phase-start" and start.get("agent_id") == saved["author_agent_id"]
                and start.get("round") == workflow.guarded_load(saved["previous_state_path"], value).get("latest_review_round")
                and start.get("slice_integration_source") == observation
                and previous_time <= workflow.timestamp(start["at"]) <= workflow.timestamp(at),
                "Invalid unstarted slice plan-gap attempt")
            before = start.get("repair_source", {}).get("manifest")
            workflow.require(isinstance(before, dict) and decision.get("source") == before
                and set(before) == {"repo_path", "head", "files", "fingerprint"}
                and before.get("repo_path") == initial["repo_path"] and before.get("head") == initial["head"]
                and before.get("fingerprint") == workflow.state.digest({key: before[key] for key in ("repo_path", "head", "files")})
                and start.get("repair_source", {}).get("contract_sha256") == workflow.guarded_sha(contract, value)
                and workflow.timestamp(start["at"]) <= workflow.timestamp(start["repair_source"]["observed_at"]),
                "Invalid unstarted slice plan-gap source")
            full = None
            if start.get("slice_integration_inventory") is not None:
                full = scope.verify_observation(start["slice_integration_inventory"], value, repo, slice_id, phase_id,
                    workflow.guarded_sha(contract, value), checkpoint_sha, workflow=workflow)
            if start.get("slice_git_integration_inventory") is not None:
                workflow.require(full is None, "Unstarted plan-gap has conflicting inventories")
                full = git.verify_observation(start["slice_git_integration_inventory"], value, repo, slice_id, phase_id,
                                              contract, checkpoint_sha, workflow=workflow)
            workflow.require(full is not None, "Unstarted plan-gap lacks its full source observation")
            if previous_full is not None:
                workflow.require(workflow.state.same_source(full, previous_full, workflow.repo_read_excludes(value, repo)),
                                 "Unstarted plan-gap full source changed")
            scope.match_scoped(full, before, names, workflow=workflow)
            scope.match_scoped(before, previous_source, names, workflow=workflow)
            if number:
                workflow.require(names.keys(before["files"]) - names.keys(previous_source["files"]) <= names.keys(reconciled),
                                 "Unstarted plan-gap source unexpectedly expanded")
            scope.match_expected(full, expected_states, names, workflow=workflow)
            prior = start.get("prior_repair_boundaries", {})
            workflow.require(isinstance(prior, dict) and all(prior.get(path) == digest for path, digest in boundaries.items()),
                             "Unstarted plan-gap omits previous boundaries")
            task_path = root / "tasks" / (phase_id + ".json")
            operation = agent.load_task(operations, phase_id, check_live_role=False)
            dispatch = load("slice_plan_gap_dispatch")
            workflow.require(workflow.guarded_load(task_path, value) == dispatch.task_for(contract, value, repo, slice_id,
                phase_id, checkpoint_path, checkpoint_sha, auth, workflow=workflow), "Unstarted plan-gap task changed")
            prefix = dispatch.bound_prompt(value, repo, slice_id, task_path, checkpoint_path, checkpoint_sha, saved,
                                           auth, assessment, workflow=workflow)
            workflow.require(operation.get("role") == original_operation.get("role") == "implementer"
                and operation.get("host") == original_operation.get("host")
                and operation.get("role_sha256") == original_operation.get("role_sha256")
                and operation.get("session_id") == saved["author_agent_id"]
                and operation.get("prompt", "").startswith(prefix), "Unstarted plan-gap used another author")
            if number:
                previous_boundary = boundary_path(contract, identifier(checkpoint_sha, number - 1), value, workflow=workflow)
                previous_marker = common.reference_marker({"path": str(previous_boundary),
                    "sha256": workflow.guarded_sha(previous_boundary, value)})
                workflow.require(operation["prompt"].splitlines().count(previous_marker) == 1,
                                 "Unstarted plan-gap lacks its predecessor")
                if pending_before:
                    workflow.require(operation["prompt"].splitlines().count(reconciliation_marker(pending_before)) == 1,
                                     "Unstarted plan-gap omits unregistered work")
            categories.append("technical")
            budget(categories, technical_limit, scope_limit)
            boundaries[str(start_path)] = workflow.guarded_sha(start_path, value)
            original_path = operations / (slice_history[0][2]["implementation_phase_id"] + "-task.json")
            workflow.guard_path(original_path, value)
            sealed.extend((*retired_paths, reserved["path"], str(original_path)))
            previous_source, previous_time, previous_full = before, workflow.timestamp(start["at"]), full
            continue
        end = workflow.guarded_load(end_path, value)
        workflow.require(isinstance(start, dict) and isinstance(end, dict)
                         and all(start.get(key) == item and end.get(key) == item for key, item in identity.items())
                         and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                         and start.get("agent_id") == saved["author_agent_id"]
                         and end.get("agent_id") in {None, saved["author_agent_id"]}
                         and end.get("status") in {"blocked", "failed", "interrupted"}
                         and end.get("start_sha256") == workflow.guarded_sha(start_path, value)
                         and start.get("slice_integration_source") == end.get("slice_integration_source") == observation
                         and previous_time <= workflow.timestamp(start["at"]) <= workflow.timestamp(end["at"]) <= workflow.timestamp(at),
                         "Invalid prior slice plan-gap attempt")
        before, after = start.get("repair_source", {}).get("manifest"), end.get("repair_source", {}).get("manifest")
        workflow.require(isinstance(before, dict) and isinstance(after, dict), "Plan-gap retry source is missing")
        for boundary, source in ((start, before), (end, after)):
            workflow.require(set(source) == {"repo_path", "head", "files", "fingerprint"}
                             and isinstance(source.get("files"), dict) and source.get("repo_path") == initial["repo_path"]
                             and source.get("head") == initial["head"]
                             and source.get("fingerprint") == workflow.state.digest(
                                 {key: source[key] for key in ("repo_path", "head", "files")})
                             and boundary.get("repair_source", {}).get("contract_sha256") == workflow.guarded_sha(contract, value)
                             and workflow.timestamp(boundary["at"]) <= workflow.timestamp(boundary["repair_source"]["observed_at"]),
                             "Invalid plan-gap retry source observation")
        full = None
        if start.get("slice_integration_inventory") is not None:
            workflow.require(end.get("slice_integration_inventory") == start["slice_integration_inventory"],
                             "Prior plan-gap inventory changed")
            full = scope.verify_observation(start["slice_integration_inventory"], value, repo, slice_id, phase_id,
                workflow.guarded_sha(contract, value), checkpoint_sha, workflow=workflow)
        if start.get("slice_git_integration_inventory") is not None:
            workflow.require(full is None and end.get("slice_git_integration_inventory") == start["slice_git_integration_inventory"],
                             "Prior Git plan-gap inventory changed")
            full = git.verify_observation(start["slice_git_integration_inventory"], value, repo, slice_id, phase_id,
                                          contract, checkpoint_sha, workflow=workflow)
        workflow.require(full is not None, "Plan-gap retry lacks its full source observation")
        if previous_full is not None:
            workflow.require(workflow.state.same_source(full, previous_full, workflow.repo_read_excludes(value, repo)),
                             "Plan-gap full source changed between attempts")
        scope.match_scoped(full, before, names, workflow=workflow)
        if number == 0:
            scope.match_scoped(before, previous_source, names, workflow=workflow)
        else:
            scope.match_scoped(before, previous_source, names, workflow=workflow)
            additions = names.keys(before["files"]) - names.keys(previous_source["files"])
            workflow.require(additions <= names.keys(reconciled), "Plan-gap retry source unexpectedly expanded")
        scope.match_expected(full, expected_states, names, workflow=workflow)
        task_path = root / "tasks" / (phase_id + ".json")
        journal_snapshot = end.get("slice_plan_gap_journal")
        journal_proof.verify(contract, value, repo, slice_id, phase_id, task_path, journal_snapshot, workflow=workflow)
        sealed.extend([str(task_path), journal_snapshot["initial_inventory"]["path"], *journal_snapshot["journal_hashes"]])
        for entry in journal_snapshot["prepared"].values():
            sealed.extend(entry["artifact_hashes"])
        if journal_snapshot["initial_inventory"].get("kind") == "git":
            sealed.append(journal_snapshot["initial_inventory"]["baselines"]["path"])
        changed = names.changed(before, after, missing=workflow.state.MISSING)
        partial_path = root / repo / "slices" / slice_id / "plan-gap-repair" / phase_id / "partial-checkpoint.json"
        partial = workflow.guarded_load(partial_path, value) if end.get("checkpoint_path") == str(partial_path) else None
        report_ref = partial.get("reconciliation") if isinstance(partial, dict) else None
        current_reconciled, reported_source = [], None
        if report_ref is not None:
            report = workflow.guarded_load(report_ref["path"], value)
            requested = report.get("paths") if isinstance(report, dict) else None
            workflow.require(isinstance(requested, list) and requested, "Invalid plan-gap reconciliation paths")
            checked = reconciliation.verify_partial(contract, value, repo, slice_id, phase_id, end, requested,
                workflow=workflow, recorded_end=end, require_current=False)
            scope.match_scoped(checked["report_source"], after, names, workflow=workflow)
            current_reconciled = checked["paths"]
            reported_source = checked["report_source"]
            reconciled.update(current_reconciled)
            report_files = names.files(checked["report_source"]["files"])
            for key in names.keys(current_reconciled):
                expected_states[key] = report_files.get(key, workflow.state.MISSING)
            sealed += [checked["partial_path"], checked["reconciliation_path"]]
        elif changed:
            workflow.require(isinstance(partial, dict) and end.get("agent_id") == saved["author_agent_id"]
                             and end.get("checkpoint_sha256") == workflow.guarded_sha(partial_path, value),
                             "Changed plan-gap retry lacks its partial checkpoint")
            expected = load("slice_repo_repair_retry").partial_checkpoint(value, repo, slice_id, phase_id, start_path, task_path,
                after, partial.get("scope_check_output"), workflow=workflow)
            expected["at"] = partial.get("at")
            workflow.require(partial == expected and workflow.timestamp(start["at"]) <= workflow.timestamp(partial["at"])
                             <= workflow.timestamp(end["at"]), "Plan-gap partial checkpoint changed")
            sealed.append(str(partial_path))
        else:
            workflow.require(end.get("checkpoint_path") is None, "Unchanged plan-gap attempt has a partial checkpoint")
        spellings = names.spellings(set(before["files"]) | set(after["files"]))
        workflow.require(changed <= names.keys(journal_snapshot["touched"]) | names.keys(current_reconciled)
                         and all(any(workflow.in_scope(path, auth["write_scopes"][slice_id], names)
                                     for path in spellings[key]) for key in changed),
                         "Plan-gap partial changes are unregistered or outside the approved scope")
        if reported_source is not None:
            next_full = reported_source
        else:
            full_files, after_files = names.files(full["files"]), names.files(after["files"])
            for key in changed:
                full_files[key] = after_files.get(key, workflow.state.MISSING)
            payload = {"repo_path": full["repo_path"], "head": full["head"], "files": full_files}
            next_full = {**payload, "fingerprint": workflow.state.digest(payload)}
        ending = end.get("slice_plan_gap_end_inventory")
        workflow.require(isinstance(ending, dict) and set(ending) == {"kind", "observation"},
                         "Plan-gap retry lacks its end inventory")
        if start.get("slice_integration_inventory") is not None:
            workflow.require(ending["kind"] == "non-git", "Plan-gap retry inventory kind changed")
            actual_full = scope.verify_observation(ending["observation"], value, repo, slice_id, phase_id,
                workflow.guarded_sha(contract, value), checkpoint_sha, workflow=workflow)
        else:
            workflow.require(ending["kind"] == "git", "Plan-gap retry inventory kind changed")
            actual_full = git.verify_observation(ending["observation"], value, repo, slice_id, phase_id,
                                                  contract, checkpoint_sha, workflow=workflow)
        workflow.require(ending["observation"].get("registered") == sorted(set(journal_snapshot["touched"]))
                         and workflow.state.same_source(actual_full, next_full, workflow.repo_read_excludes(value, repo)),
                         "Plan-gap retry end inventory differs from its accounted changes")
        scope.match_scoped(actual_full, after, names, workflow=workflow)
        next_full = actual_full
        prior = start.get("prior_repair_boundaries", {})
        workflow.require(isinstance(prior, dict) and all(prior.get(path) == digest for path, digest in boundaries.items()),
                         "Plan-gap retry omits a previous phase boundary")
        operation = agent.load_task(operations, phase_id, check_live_role=False)
        declaration = workflow.guarded_load(operations / (phase_id + "-dispatch.json"), value)
        agent.validate_dispatch(operation, declaration, start)
        prefix = load("slice_plan_gap_dispatch").bound_prompt(value, repo, slice_id, task_path, checkpoint_path,
            checkpoint_sha, saved, auth, assessment, workflow=workflow)
        workflow.require(operation.get("role") == original_operation.get("role") == "implementer"
                         and operation.get("host") == original_operation.get("host")
                         and operation.get("role_sha256") == original_operation.get("role_sha256")
                         and operation.get("session_id") == saved["author_agent_id"]
                         and operation.get("prompt", "").startswith(prefix),
                         "Previous plan-gap retry used another author")
        if number:
            previous_end = boundary_path(contract, identifier(checkpoint_sha, number - 1), value, workflow=workflow)
            marker = common.reference_marker({"path": str(previous_end), "sha256": workflow.guarded_sha(previous_end, value)})
            workflow.require(operation.get("prompt", "").splitlines().count(marker) == 1,
                             "Plan-gap retry does not bind its predecessor")
            if pending_before:
                workflow.require(operation["prompt"].splitlines().count(reconciliation_marker(pending_before)) == 1,
                                 "Plan-gap retry omits its unregistered work")
        observed = agent.inspect(operations, phase_id, recorded_end=end)
        evidence = partial_path.parent / "evidence"
        category = failure_category(observed, operations, phase_id, report_ref, evidence)
        workflow.require(category is not None, "Previous plan-gap result is not retryable")
        categories.append(category)
        budget(categories, technical_limit, scope_limit)
        operation_paths = workflow.agent_operation_seals(str(contract), value, end)
        workflow.require(bool(operation_paths), "Previous plan-gap operation evidence is missing")
        adoption_paths = adoption.validate(contract, value, repo, task_path, evidence, after, workflow=workflow)
        if adoption_paths:
            observed_agent = observed.get("agent") if isinstance(observed.get("agent"), dict) else {}
            observed_id = observed_agent.get("session_id", observed.get("session_id"))
            workflow.require(end.get("agent_id") == saved["author_agent_id"] == observed_id,
                             "Plan-gap adoption is not bound to the observed original author")
        for path in adoption_paths:
            if Path(path).parent.name == "adoptions":
                recognized.add(workflow.guarded_load(path, value)["path"])
        for key in names.keys(reconciled):
            after_files = names.files(after["files"])
            if key in after_files:
                expected_states[key] = after_files[key]
        for path in (start_path, end_path):
            boundaries[str(path)] = workflow.guarded_sha(path, value)
        sealed.extend((str(start_path), str(end_path), reserved["path"], *operation_paths, *adoption_paths))
        previous_source, previous_time, previous_full = after, workflow.timestamp(end["at"]), next_full
    return {"sealed_paths": sorted(set(sealed)), "source": previous_source, "reconciled": sorted(reconciled),
            "recognized": sorted(recognized), "expected_states": expected_states, "full_source": previous_full,
            **budget(categories, technical_limit, scope_limit)}
