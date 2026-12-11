"""Audit bounded unsubmitted integration-author retries on unchanged source."""

import importlib.util
from datetime import datetime, timezone
from pathlib import Path
import re


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_repo_retry_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agent = load("agent_operation")
common = load("agent_repair_retry")
reservation = load("slice_repo_repair_reservation")
reconciliation = load("slice_repo_scope_reconciliation")
adoption = load("slice_adoption_proof")
git_inventory = load("git_slice_inventory")
response = load("agent_slice_repair_result")


def identifier(checkpoint_sha, attempt):
    if not isinstance(checkpoint_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", checkpoint_sha) or type(attempt) is not int or attempt < 0:
        raise ValueError("Invalid slice repo retry identifier")
    return "auto-slice-repo-repair-" + checkpoint_sha + ("-retry-" + str(attempt) if attempt else "")


def attempt_number(identifier_value, checkpoint_sha):
    base = identifier(checkpoint_sha, 0)
    if identifier_value == base:
        return 0
    match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", identifier_value or "")
    if not match:
        raise ValueError("Slice repo repair phase differs from its checkpoint")
    return int(match.group(1))


def boundary_path(contract, phase_id, value, *, workflow):
    marker, *_ = load("slice_repo_preintent").paths(contract, phase_id)
    workflow.guard_path(marker, value)
    with agent.operation_journal.open_directory(marker.parent) as directory:
        retired = agent.operation_journal.exists_at(directory, marker.name)
    return marker if retired else Path(contract).parent / "telemetry" / (phase_id + "-end.json")


def failure(observation, operations, phase_id):
    status = observation.get("status") if isinstance(observation, dict) else None
    return common.observed_failure(observation, operations, phase_id, agent_operation=agent,
                                   allow_unobserved_session=status in {"process-failed", "invalid-result", "incomplete-result"})


def failure_category(observation, operations, phase_id, reconciliation, evidence, rounds, round_number):
    technical = failure(observation, operations, phase_id)
    if technical is not None:
        return "technical"
    author = observation.get("agent") if isinstance(observation, dict) else None
    if reconciliation is not None and isinstance(author, dict) and author.get("status") == "completed":
        try:
            handoff = response.decode(author.get("result"))
            if handoff.get("status") == "done":
                response.handoff_paths(handoff, evidence, rounds, round_number)
                return "scope-reconciliation"
        except (ValueError, KeyError, TypeError):
            pass
    return None


def validate_chain(contract_path, value, repo, slice_id, checkpoint_path, checkpoint_sha, saved, count, at, *, workflow,
                   slice_cache=None, details=None):
    """Replay every earlier technical failure; no partial source is silently adopted."""
    contract, root = Path(contract_path), Path(contract_path).parent
    technical_limit = value.get("autonomy", {}).get("technical_retries")
    scope_limit = value.get("autonomy", {}).get("scope_reconciliation_retries", 0)
    workflow.require(type(technical_limit) is int and type(scope_limit) is int and scope_limit >= 0,
                     "Invalid slice repo retry budgets")
    limit = technical_limit + scope_limit
    workflow.require(type(limit) is int and type(count) is int and 0 <= count <= limit + 1,
                     "Slice repo repair technical retry budget exceeded")
    original = workflow.manifest(value, repo, saved["start_manifest"])
    operations = root / "operations"
    sealed, prior = [], {}
    all_reconciled, all_recognized, expected_states = set(), set(), {}
    last_source = original
    last_at = workflow.timestamp(saved["at"])
    technical_used = scope_used = 0
    for number in range(count):
        phase_id = identifier(checkpoint_sha, number)
        start_path, end_path = (root / "telemetry" / (phase_id + suffix) for suffix in ("-start.json", "-end.json"))
        for path in (operations, start_path, end_path):
            workflow.guard_path(path, value)
        start = workflow.guarded_load(start_path, value)
        identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo, "slice_id": slice_id,
                    "phase_id": phase_id, "phase": "review-fix", "action": "integration-fix",
                    "previous_state_path": saved["previous_state_path"], "previous_state_sha256": saved["previous_state_sha256"],
                    "integration_checkpoint_path": str(checkpoint_path), "integration_checkpoint_sha256": checkpoint_sha}
        preintent = load("slice_repo_preintent")
        marker, *_ = preintent.paths(contract, phase_id)
        workflow.guard_path(marker, value)
        with agent.operation_journal.open_directory(operations) as directory:
            retired = agent.operation_journal.exists_at(directory, marker.name)
        if retired:
            retired_paths = preintent.validate(contract, value, repo, slice_id, phase_id, checkpoint_path, checkpoint_sha,
                workflow=workflow, journal=agent.operation_journal, agent=agent, live=False)
            decision = workflow.guarded_load(marker, value)
            target = workflow.guarded_load(saved["previous_state_path"], value)
            workflow.require(isinstance(start, dict) and all(start.get(key) == item for key, item in identity.items())
                and start.get("event") == "phase-start" and start.get("agent_id") == saved["author_agent_id"]
                and start.get("round") == target.get("latest_review_round")
                and last_at <= workflow.timestamp(start["at"]) <= workflow.timestamp(at),
                "Invalid unstarted slice repo repair attempt")
            observation = start.get("slice_integration_source")
            workflow.require(isinstance(observation, dict) and isinstance(observation.get("reservation_path"), str)
                             and isinstance(observation.get("reservation_sha256"), str),
                             "Unstarted integration reservation is missing")
            auth = reservation.authorization.verify_historical(contract, repo, saved["authorization_path"],
                saved["authorization_sha256"], workflow=workflow, slice_cache=slice_cache)
            reserved = reservation.verify_historical(contract, repo, observation["reservation_path"],
                observation["reservation_sha256"], auth["previous_state_path"], workflow=workflow, slice_cache=slice_cache)
            expected = {"path": str(checkpoint_path), "sha256": checkpoint_sha, "author_agent_id": saved["author_agent_id"],
                "previous_state_path": saved["previous_state_path"], "previous_state_sha256": saved["previous_state_sha256"],
                "start_manifest": saved["start_manifest"], "start_manifest_sha256": saved["start_manifest_sha256"],
                "authorization_path": saved["authorization_path"], "authorization_sha256": saved["authorization_sha256"],
                "reservation_path": reserved["path"], "reservation_sha256": reserved["sha256"]}
            workflow.require(observation == expected and reserved["record"]["authorization_path"] == saved["authorization_path"]
                and reserved["record"]["authorization_sha256"] == saved["authorization_sha256"],
                "Unstarted integration reservation differs")
            before = start.get("repair_source", {}).get("manifest")
            workflow.require(isinstance(before, dict) and decision.get("source") == before
                and set(before) == {"repo_path", "head", "files", "fingerprint"}
                and isinstance(before.get("files"), dict) and before.get("repo_path") == original["repo_path"]
                and before.get("head") == original["head"] and before.get("fingerprint") == workflow.state.digest(
                    {key: before[key] for key in ("repo_path", "head", "files")})
                and start["repair_source"].get("contract_sha256") == workflow.guarded_sha(contract, value),
                "Invalid unstarted integration source")
            names = workflow.source_names(value, repo)
            full = None
            if start.get("slice_integration_inventory") is not None:
                full = reconciliation.verify_observation(start["slice_integration_inventory"], value, repo, slice_id, phase_id,
                    workflow.guarded_sha(contract, value), checkpoint_sha, workflow=workflow)
            if start.get("slice_git_integration_inventory") is not None:
                workflow.require(full is None, "Unstarted integration has conflicting inventories")
                full = git_inventory.verify_observation(start["slice_git_integration_inventory"], value, repo, slice_id,
                                                        phase_id, contract, checkpoint_sha, workflow=workflow)
            workflow.require(full is not None, "Unstarted integration lacks its full source observation")
            reconciliation.match_scoped(full, before, names, workflow=workflow)
            if number == 0:
                reconciliation.match_scoped(before, last_source, names, workflow=workflow)
            else:
                workflow.require(workflow.state.same_source(before, last_source, workflow.repo_read_excludes(value, repo)),
                                 "Unstarted integration differs from previous source")
            reconciliation.match_expected(full, expected_states, names, workflow=workflow)
            boundaries = start.get("prior_repair_boundaries", {})
            workflow.require(isinstance(boundaries, dict) and all(boundaries.get(path) == digest for path, digest in prior.items()),
                             "Unstarted integration omits prior boundaries")
            task = agent.load_task(operations, phase_id, check_live_role=False)
            history = workflow.history(root / repo / "slices" / slice_id, value)
            original_phase = history[0][2]["implementation_phase_id"]
            original_path = operations / (original_phase + "-task.json")
            original_task = agent.load_task(operations, original_phase, check_live_role=False)
            review = workflow.guarded_load(auth["review_path"], value)
            prefix = load("slice_repo_repair_dispatch").bound_prompt(value, repo, slice_id, checkpoint_path, checkpoint_sha,
                                                                     saved, auth, review, workflow=workflow)
            workflow.require(task.get("role") == original_task.get("role") == "implementer"
                and task.get("host") == original_task.get("host") and task.get("role_sha256") == original_task.get("role_sha256")
                and task.get("session_id") == saved["author_agent_id"] and task.get("prompt", "").startswith(prefix),
                "Unstarted integration differs from its original author or findings")
            if number:
                previous_boundary = boundary_path(contract, identifier(checkpoint_sha, number - 1), value, workflow=workflow)
                reference = common.reference_marker({"path": str(previous_boundary),
                                                     "sha256": workflow.guarded_sha(previous_boundary, value)})
                workflow.require(task["prompt"].splitlines().count(reference) == 1,
                                 "Unstarted integration lacks its predecessor")
                pending = sorted(names.keys(all_reconciled) - names.keys(all_recognized))
                if pending:
                    workflow.require(task["prompt"].splitlines().count(reconciliation.prompt_marker(pending)) == 1,
                                     "Unstarted integration lacks reconciliation")
            artifact_path = root / "tasks" / (phase_id + ".json")
            source_task = workflow.guarded_load(history[0][2]["implementation_task_path"], value)
            directory = root / repo / "slices" / slice_id / "repo-review-repair" / phase_id
            expected_task = {**source_task, "slice_author_phase_id": phase_id, "evidence_dir": str(directory / "evidence"),
                "findings": str(workflow.guarded_resolve(auth["review_path"], value)), "round_dir": str(directory / "round"),
                "source_scope": str(directory / "source-scope.json"), "integration_checkpoint_path": str(checkpoint_path),
                "integration_checkpoint_sha256": checkpoint_sha}
            workflow.require(workflow.guarded_load(artifact_path, value) == expected_task, "Unstarted integration task changed")
            workflow.require(workflow.scope_input(expected_task["source_scope"], value) == sorted(original["files"]),
                             "Unstarted integration scope changed")
            sealed.extend((str(artifact_path), expected_task["source_scope"]))
            writers = [item for item in auth["execution_order"] if item in auth["edit_paths"]]
            if len(writers) > 1 and writers[-1] == slice_id:
                refresh = load("slice_repo_final_refresh")
                context = refresh.context(contract, value, repo, slice_id, phase_id, saved, checkpoint_path,
                                          checkpoint_sha, reserved, workflow=workflow)
                expected_final = {**source_task, "slice_author_phase_id": phase_id, "repo_refresh_phase_id": phase_id,
                    "repo_refresh_all": True, "evidence_dir": context["evidence_dir"],
                    "findings": str(workflow.guarded_resolve(auth["review_path"], value)), "round_dir": context["round_dir"],
                    "integration_checkpoint_path": str(checkpoint_path), "integration_checkpoint_sha256": checkpoint_sha,
                    "source_scope": context["source_scope_path"]}
                workflow.require(task["prompt"].splitlines().count(refresh.prompt_marker(context)) == 1
                    and workflow.guarded_load(context["task_path"], value) == expected_final
                    and workflow.scope_input(context["source_scope_path"], value) == sorted(original["files"]),
                    "Unstarted integration final refresh changed")
                sealed.extend((context["task_path"], context["source_scope_path"]))
            technical_used += 1
            workflow.require(technical_used <= technical_limit, "Slice repo repair retry category budget exceeded")
            prior[str(start_path)] = workflow.guarded_sha(start_path, value)
            last_at, last_source = workflow.timestamp(start["at"]), before
            sealed.extend((*retired_paths, reserved["path"], str(original_path)))
            continue
        end = workflow.guarded_load(end_path, value)
        workflow.require(isinstance(start, dict) and isinstance(end, dict)
                         and all(start.get(key) == item and end.get(key) == item for key, item in identity.items())
                         and start.get("agent_id") == saved["author_agent_id"]
                         and end.get("agent_id") in {None, saved["author_agent_id"]}
                         and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                         and end.get("status") in {"blocked", "failed", "interrupted"}
                         and end.get("start_sha256") == workflow.guarded_sha(start_path, value)
                         and last_at <= workflow.timestamp(start["at"]) <= workflow.timestamp(end["at"]) <= workflow.timestamp(at),
                         "Invalid prior slice repo repair attempt")
        full_start = None
        if start.get("slice_integration_inventory") is not None:
            workflow.require(end.get("slice_integration_inventory") == start["slice_integration_inventory"],
                             "Prior integration inventory changed")
            full_start = reconciliation.verify_observation(start["slice_integration_inventory"], value, repo, slice_id, phase_id,
                workflow.guarded_sha(contract, value), checkpoint_sha, workflow=workflow)
        else:
            workflow.require(end.get("slice_integration_inventory") is None, "Unexpected prior integration inventory")
        if start.get("slice_git_integration_inventory") is not None:
            workflow.require(end.get("slice_git_integration_inventory") == start["slice_git_integration_inventory"],
                             "Prior Git integration inventory changed")
            workflow.require(full_start is None, "Integration phase cannot bind two repository inventories")
            full_start = git_inventory.verify_observation(start["slice_git_integration_inventory"], value, repo, slice_id, phase_id,
                                                          contract, checkpoint_sha, workflow=workflow)
        else:
            workflow.require(end.get("slice_git_integration_inventory") is None, "Unexpected prior Git integration inventory")
        observation = start.get("slice_integration_source")
        workflow.require(isinstance(observation, dict) and observation == end.get("slice_integration_source")
                         and isinstance(observation.get("reservation_path"), str)
                         and isinstance(observation.get("reservation_sha256"), str), "Prior integration source binding changed")
        auth = reservation.authorization.verify_historical(contract, repo, saved["authorization_path"],
            saved["authorization_sha256"], workflow=workflow, slice_cache=slice_cache)
        reserved = reservation.verify_historical(contract, repo, observation["reservation_path"],
            observation["reservation_sha256"], auth["previous_state_path"], workflow=workflow, slice_cache=slice_cache)
        expected_observation = {"path": str(checkpoint_path), "sha256": checkpoint_sha,
            "author_agent_id": saved["author_agent_id"], "previous_state_path": saved["previous_state_path"],
            "previous_state_sha256": saved["previous_state_sha256"], "start_manifest": saved["start_manifest"],
            "start_manifest_sha256": saved["start_manifest_sha256"], "authorization_path": saved["authorization_path"],
            "authorization_sha256": saved["authorization_sha256"], "reservation_path": reserved["path"],
            "reservation_sha256": reserved["sha256"]}
        workflow.require(observation == expected_observation
                         and reserved["record"]["authorization_path"] == saved["authorization_path"]
                         and reserved["record"]["authorization_sha256"] == saved["authorization_sha256"],
                         "Prior integration reservation differs from its checkpoint")
        before, after = start.get("repair_source", {}).get("manifest"), end.get("repair_source", {}).get("manifest")
        workflow.require(isinstance(before, dict) and isinstance(after, dict) and before.get("head") == after.get("head"),
                         "Integration retry source differs from its predecessor")
        if number == 0 and full_start is not None:
            reconciliation.match_scoped(before, last_source, workflow.source_names(value, repo), workflow=workflow)
        else:
            workflow.require(workflow.state.same_source(before, last_source, workflow.repo_read_excludes(value, repo)),
                             "Integration retry source differs from its predecessor")
        for boundary, source in ((start, before), (end, after)):
            workflow.require(set(source) == {"repo_path", "head", "files", "fingerprint"}
                             and isinstance(source.get("files"), dict) and source.get("repo_path") == original["repo_path"]
                             and source.get("fingerprint") == workflow.state.digest(
                                 {key: source[key] for key in ("repo_path", "head", "files")})
                             and boundary.get("repair_source", {}).get("contract_sha256") == workflow.guarded_sha(contract, value),
                             "Invalid integration retry source observation")
        names = workflow.source_names(value, repo)
        if expected_states:
            workflow.require(full_start is not None, "Integration retry lacks the full source observation")
            reconciliation.match_expected(full_start, expected_states, names, workflow=workflow)
        if start.get("slice_integration_inventory") is not None:
            reconciliation.match_scoped(start["slice_integration_inventory"]["source"], before, names, workflow=workflow)
        if start.get("slice_git_integration_inventory") is not None:
            reconciliation.match_scoped(start["slice_git_integration_inventory"]["source"], before, names, workflow=workflow)
        changed = names.changed(before, after, missing=workflow.state.MISSING)
        partial_path = root / repo / "slices" / slice_id / "repo-review-repair" / phase_id / "partial-checkpoint.json"
        partial = (workflow.guarded_load(partial_path, value) if end.get("checkpoint_path") == str(partial_path) else None)
        reconciliation_ref = partial.get("reconciliation") if isinstance(partial, dict) else None
        reconciled = []
        if reconciliation_ref is not None:
            workflow.require(isinstance(reconciliation_ref, dict) and set(reconciliation_ref) == {"path", "sha256"}
                             and reconciliation_ref["path"] == str(partial_path.parent / "reconciliation.json")
                             and workflow.guarded_sha(reconciliation_ref["path"], value) == reconciliation_ref["sha256"],
                             "Integration reconciliation changed")
            record = workflow.guarded_load(reconciliation_ref["path"], value)
            workflow.require(isinstance(record, dict) and isinstance(record.get("report"), dict),
                             "Invalid integration reconciliation")
            git_report = record.get("kind") == "git-scope-v1"
            verifier = git_inventory.verify_phase_report if git_report else reconciliation.verify_phase_report
            checked = verifier(contract, value, repo, slice_id, phase_id, start_path,
                root / "tasks" / (phase_id + ".json"), auth, record["report"], workflow=workflow)
            expected_record = {"schema_version": 1, **({"kind": "git-scope-v1"} if git_report else {}),
                               "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
                               "phase_id": phase_id, **checked, "report": record["report"]}
            workflow.require(record == expected_record, "Integration reconciliation differs from its phase")
            reconciliation.match_scoped(record["report"]["source"], after, names, workflow=workflow)
            reconciled = checked["paths"]
            all_reconciled.update(reconciled)
            report_files = names.files(record["report"]["source"]["files"])
            for key in names.keys(reconciled):
                expected_states[key] = report_files.get(key, workflow.state.MISSING)
            sealed.append(reconciliation_ref["path"])
        extra_changed = changed - names.keys(auth["edit_paths"][slice_id])
        workflow.require(extra_changed <= names.keys(all_reconciled),
                         "Partial integration edits exceed the authorized paths")
        if changed or reconciliation_ref is not None:
            workflow.require(end.get("agent_id") == saved["author_agent_id"], "Partial integration author was not observed")
            workflow.guard_path(partial_path, value)
            partial = workflow.guarded_load(partial_path, value)
            expected_partial = partial_checkpoint(value, repo, slice_id, phase_id, start_path, root / "tasks" / (phase_id + ".json"),
                                                  after, partial.get("scope_check_output") if isinstance(partial, dict) else None,
                                                  workflow=workflow, reconciliation=reconciliation_ref)
            expected_partial["at"] = partial.get("at") if isinstance(partial, dict) else None
            captured = partial.get("source") if isinstance(partial, dict) else None
            workflow.require(isinstance(captured, dict) and set(captured) == {"repo_path", "head", "files", "fingerprint"}
                             and isinstance(captured.get("files"), dict)
                             and captured["fingerprint"] == workflow.state.digest(
                                 {key: captured[key] for key in ("repo_path", "head", "files")}),
                             "Partial integration checkpoint source differs")
            if reconciliation_ref is not None:
                reconciliation.match_scoped(after, captured, names, workflow=workflow)
            else:
                workflow.require(workflow.state.same_source(captured, after, workflow.repo_read_excludes(value, repo)),
                                 "Partial integration checkpoint source differs")
            expected_partial["source"] = captured
            differences = [key for key in expected_partial if partial.get(key) != expected_partial[key]]
            if end.get("checkpoint_path") != str(partial_path):
                differences.append("end checkpoint path")
            if end.get("checkpoint_sha256") != workflow.guarded_sha(partial_path, value):
                differences.append("end checkpoint hash")
            if not workflow.timestamp(start["at"]) <= workflow.timestamp(partial["at"]) <= workflow.timestamp(end["at"]):
                differences.append("timestamp")
            workflow.require(not differences, "Partial integration checkpoint differs: " + ", ".join(differences))
            sealed.append(str(partial_path))
        else:
            workflow.require(end.get("checkpoint_path") is None, "Unchanged integration attempt has an unexpected checkpoint")
        boundaries = start.get("prior_repair_boundaries", {})
        workflow.require(isinstance(boundaries, dict) and all(boundaries.get(path) == digest for path, digest in prior.items()),
                         "Integration retry omits a previous phase boundary")
        task = agent.load_task(operations, phase_id, check_live_role=False)
        declaration = workflow.guarded_load(operations / (phase_id + "-dispatch.json"), value)
        agent.validate_dispatch(task, declaration, start)
        workflow.require(task.get("role") == "implementer" and task.get("session_id") == saved["author_agent_id"],
                         "Previous integration retry used another author")
        if number:
            prior_end = boundary_path(contract, identifier(checkpoint_sha, number - 1), value, workflow=workflow)
            marker = common.reference_marker({"path": str(prior_end), "sha256": workflow.guarded_sha(prior_end, value)})
            workflow.require(task.get("prompt", "").splitlines().count(marker) == 1,
                             "Integration retry does not bind its predecessor")
        observed = agent.inspect(operations, phase_id, recorded_end=end)
        review = workflow.guarded_load(auth["review_path"], value)
        directory = root / repo / "slices" / slice_id / "repo-review-repair" / phase_id
        category = failure_category(observed, operations, phase_id, reconciliation_ref,
                                    directory / "evidence", directory / "round", review["round"])
        workflow.require(category is not None, "Previous integration result is not retryable")
        if category == "technical":
            technical_used += 1
        else:
            scope_used += 1
        workflow.require(technical_used <= technical_limit and scope_used <= scope_limit,
                         "Slice repo repair retry category budget exceeded")
        operation_paths = workflow.agent_operation_seals(str(contract), value, end)
        workflow.require(bool(operation_paths), "Previous integration operation evidence is missing")
        artifact_task_path = root / "tasks" / (phase_id + ".json")
        artifact_task = workflow.guarded_load(artifact_task_path, value)
        adoption_paths = adoption.validate(contract, value, repo, artifact_task_path, artifact_task["evidence_dir"],
                                            after, workflow=workflow)
        if adoption_paths:
            observed_agent = observed.get("agent") if isinstance(observed, dict) else None
            observed_id = (observed_agent.get("session_id") if isinstance(observed_agent, dict)
                           else observed.get("session_id") if isinstance(observed, dict) else None)
            workflow.require(end.get("agent_id") == saved["author_agent_id"] == observed_id,
                             "Prior adoption is not bound to the observed original author")
        for path in adoption_paths:
            if Path(path).parent.name == "adoptions":
                all_recognized.add(workflow.guarded_load(path, value)["path"])
        workflow.require(extra_changed <= names.keys(all_recognized) | names.keys(reconciled),
                         "Partial integration edits lack author adoption or a new reconciliation")
        after_files = names.files(after["files"])
        for key in names.keys(all_reconciled) & after_files.keys():
            expected_states[key] = after_files[key]
        for path in (start_path, end_path):
            prior[str(path)] = workflow.guarded_sha(path, value)
        sealed.extend((str(start_path), str(end_path), reserved["path"], *operation_paths, *adoption_paths))
        last_at = workflow.timestamp(end["at"])
        last_source = after
    if details is not None:
        details.update(reconciled=sorted(all_reconciled), recognized=sorted(all_recognized), expected_states=expected_states,
                       technical_used=technical_used, scope_used=scope_used)
    return sealed, last_source


def partial_checkpoint(value, repo, slice_id, phase_id, start_path, task_path, source, output, *, workflow, reconciliation=None):
    workflow.require((isinstance(output, str) and output.strip().endswith("scope-check ok")) or
                     (output is None and isinstance(reconciliation, dict) and set(reconciliation) == {"path", "sha256"}),
                     "Partial integration scope was not confirmed")
    result = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
            "phase_id": phase_id, "start_sha256": workflow.guarded_sha(start_path, value),
            "task_sha256": workflow.guarded_sha(task_path, value), "source": source,
            "scope_check_output": output, "at": datetime.now(timezone.utc).isoformat()}
    if reconciliation is not None:
        result["reconciliation"] = reconciliation
    return result


def verified_paths(contract_path, value, repo, slice_id, checkpoint_path, checkpoint_sha, saved, count, at, *, workflow):
    """Return reconciliation and adoption paths from one fully validated retry chain."""
    details = {}
    validate_chain(contract_path, value, repo, slice_id, checkpoint_path, checkpoint_sha, saved, count, at,
                   workflow=workflow, details=details)
    return details["reconciled"], details["recognized"]
