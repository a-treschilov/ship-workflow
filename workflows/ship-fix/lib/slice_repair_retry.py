"""Audit bounded, unsubmitted slice repair retries on unchanged source."""

import importlib.util
from pathlib import Path
from datetime import datetime, timezone


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_repair_retry_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agent = load("agent_operation")
retry = load("agent_repair_retry")
response = load("agent_slice_repair_result")
binding = load("slice_author_binding")


def observed_failure(observation, operations, identifier, *, agent_operation):
    status = observation.get("status") if isinstance(observation, dict) else None
    allow_missing = status in {"process-failed", "invalid-result", "incomplete-result"}
    return retry.observed_failure(observation, operations, identifier, agent_operation=agent_operation,
                                  allow_unobserved_session=allow_missing)


def base_identifier(previous_path, value, *, workflow):
    return "auto-slice-repair-" + workflow.guarded_sha(previous_path, value)


def boundary_path(contract, identifier, value, *, workflow):
    marker, *_ = load("slice_repair_preintent").paths(contract, identifier)
    workflow.guard_path(marker, value)
    with agent.operation_journal.open_directory(marker.parent) as directory:
        retired = agent.operation_journal.exists_at(directory, marker.name)
    return marker if retired else Path(contract).parent / "telemetry" / (identifier + "-end.json")


def capture_partial(value, repo, slice_id, previous, start, *, workflow):
    """Capture exactly the source scope the phase-end helper will capture."""
    source = start.get("repair_source", {}).get("manifest")
    workflow.require(isinstance(source, dict) and isinstance(source.get("files"), dict), "Missing repair start source")
    scope = set(previous.get("touched", [])) | set(previous.get("source_scope", [])) | set(source["files"])
    marker = Path(value["repo_paths"][repo]) / ".git"
    if not workflow.guarded_exists(marker, value):
        item = workflow.selected_slice(value, repo, slice_id, value["slice_schedules"][repo]["path"])
        scope.update(workflow.slice_capture_paths(value, repo, item["write_scope"]))
    def capture():
        return workflow.state.capture(value["repo_paths"][repo], sorted(scope), previous.get("excludes", []),
                                      workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
    first, second = capture(), capture()
    workflow.require(first == second and first.get("head") == source.get("head"),
                     "Slice source changed during partial repair capture")
    return first


def checkpoint(value, repo, slice_id, previous_path, previous, identifier, start_path, start, partial, *, workflow):
    findings = workflow.guarded_load(previous["review_path"], value).get("findings")
    workflow.require(isinstance(findings, list) and findings and all(isinstance(item.get("id"), str) for item in findings),
                     "Partial slice repair lacks current findings")
    return {"schema_version": 2, "kind": "ship-partial-repair-checkpoint-v1", "run_id": value["run_id"],
            "repo": repo, "slice_id": slice_id, "phase_id": identifier, "author_agent_id": previous["author_agent_id"],
            "previous_state_sha256": workflow.guarded_sha(previous_path, value), "start_sha256": workflow.guarded_sha(start_path, value),
            "at": datetime.now(timezone.utc).isoformat(), "source_fingerprint": partial["fingerprint"], "status": "blocked",
            "completed": [], "unfinished": [{"id": item["id"], "reason": "Verification was not submitted"} for item in findings]}


def recovery(value, repo, slice_id, identifier, next_id, previous, start_path, start, end_path, end, *, workflow):
    before, after = start["repair_source"]["manifest"], end["repair_source"]["manifest"]
    names = workflow.state.PathNames(before["repo_path"], workflow.repo_read_excludes(value, repo))
    changed = sorted(names.changed(before, after, missing=workflow.state.MISSING))
    item = workflow.selected_slice(value, repo, slice_id, value["slice_schedules"][repo]["path"])
    workflow.require(changed and all(workflow.in_scope(path, item["write_scope"], names) for path in changed),
                     "Partial repair changes are outside the slice scope")
    findings = workflow.guarded_load(previous["review_path"], value)["findings"]
    return {"schema_version": 2, "kind": "ship-partial-repair-recovery-v1", "run_id": value["run_id"], "repo": repo,
            "slice_id": slice_id, "action": "review-fix", "phase_id": identifier,
            "start_sha256": workflow.guarded_sha(start_path, value), "end_sha256": workflow.guarded_sha(end_path, value),
            "before_fingerprint": before["fingerprint"], "partial_fingerprint": after["fingerprint"],
            "author_agent_id": previous["author_agent_id"], "retry_phase_id": next_id,
            "at": datetime.now(timezone.utc).isoformat(), "changed_paths": changed,
            "finding_ids": [item["id"] for item in findings], "remaining_work": "Complete and independently verify the findings"}


def validate_chain(contract_path, value, repo, slice_id, previous_path, previous, count, at, *, workflow):
    contract, root = Path(contract_path), Path(contract_path).parent
    operations = root / "operations"
    base = base_identifier(previous_path, value, workflow=workflow)
    workflow.require(type(count) is int and 0 <= count <= value["autonomy"]["technical_retries"],
                     "Slice repair technical retry budget exceeded")
    sealed, last_end, prior = [], workflow.timestamp(previous["at"]), {}
    last_source, expected_recovery = None, None
    for number in range(count):
        identifier = base if number == 0 else base + "-retry-" + str(number)
        start_path, end_path = (root / "telemetry" / (identifier + suffix) for suffix in ("-start.json", "-end.json"))
        task_path = root / "tasks" / (identifier + ".json")
        for path in (operations, start_path, end_path, task_path):
            workflow.guard_path(path, value)
        start = workflow.guarded_load(start_path, value)
        preintent = load("slice_repair_preintent")
        marker, *_ = preintent.paths(contract, identifier)
        workflow.guard_path(marker, value)
        with agent.operation_journal.open_directory(operations) as directory:
            retired = agent.operation_journal.exists_at(directory, marker.name)
        if retired:
            retired_paths = preintent.validate(contract, value, repo, slice_id, identifier, previous_path,
                workflow=workflow, journal=agent.operation_journal, agent=agent, live=False)
            decision = workflow.guarded_load(marker, value)
            identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo, "slice_id": slice_id,
                "phase_id": identifier, "phase": "review-fix", "action": "review-fix",
                "previous_state_path": str(previous_path), "previous_state_sha256": workflow.guarded_sha(previous_path, value),
                "round": previous["latest_review_round"], "agent_id": previous["author_agent_id"]}
            workflow.require(isinstance(start, dict) and all(start.get(key) == item for key, item in identity.items())
                and start.get("event") == "phase-start" and last_end <= workflow.timestamp(start["at"]) <= workflow.timestamp(at),
                "Invalid unstarted slice repair attempt")
            references = start.get("prior_repair_boundaries", {})
            workflow.require(isinstance(references, dict) and all(references.get(path) == digest for path, digest in prior.items()),
                             "Unstarted slice repair omits prior boundaries")
            source = start.get("repair_source", {}).get("manifest")
            observation = start.get("slice_repair_source")
            workflow.require(isinstance(source, dict) and decision.get("source") == source
                and isinstance(observation, dict) and decision.get("slice_source") == observation
                and observation.get("repair_state") == {"path": str(previous_path),
                    "sha256": workflow.guarded_sha(previous_path, value)}
                and start.get("repair_recovery_path") == expected_recovery,
                "Unstarted slice repair source or recovery differs")
            if last_source is not None:
                workflow.require(workflow.state.same_source(last_source, source, workflow.repo_read_excludes(value, repo)),
                                 "Unstarted slice repair differs from the previous source")
            if expected_recovery is not None:
                workflow.require(start.get("repair_recovery_sha256") == workflow.guarded_sha(expected_recovery, value),
                                 "Unstarted slice repair recovery changed")
            sealed.extend(binding.verify_historical(contract, value, repo, slice_id, observation, start["at"],
                                                    workflow=workflow, partial_source=last_source))
            reference = observation["manifest"]
            names = workflow.state.PathNames(reference["repo_path"], workflow.repo_read_excludes(value, repo))
            expected_files, actual_files = names.files(reference["files"]), names.files(source["files"])
            workflow.require(source["repo_path"] == reference["repo_path"] and source["head"] == reference["head"]
                and all(expected_files.get(key, workflow.state.MISSING) == content for key, content in actual_files.items()),
                "Unstarted slice repair start source differs")
            task = agent.load_task(operations, identifier, check_live_role=False)
            workflow.require(task.get("role") == "implementer" and task.get("session_id") == previous["author_agent_id"]
                and task.get("prompt", "").startswith(response.bound_prompt(value, repo, slice_id, previous_path,
                    previous, task_path, value["slice_schedules"][repo]["sha256"])),
                "Unstarted slice repair dispatch differs from review")
            if number:
                prior_id = base if number == 1 else base + "-retry-" + str(number - 1)
                previous_boundary = boundary_path(contract, prior_id, value, workflow=workflow)
                reference_marker = retry.reference_marker({"path": str(previous_boundary),
                                                           "sha256": workflow.guarded_sha(previous_boundary, value)})
                workflow.require(task["prompt"].splitlines().count(reference_marker) == 1,
                                 "Unstarted slice repair lacks its previous attempt")
            artifact_task = workflow.guarded_load(task_path, value)
            slice_events = workflow.history(root / repo / "slices" / slice_id, value)
            workflow.require(slice_events and slice_events[0][2].get("implementation_task_path")
                             and isinstance(slice_events[0][2].get("implementation_phase_id"), str),
                             "Unstarted slice repair lacks its original task")
            original_path = slice_events[0][2]["implementation_task_path"]
            workflow.guard_path(original_path, value)
            original = workflow.guarded_load(original_path, value)
            original_phase = slice_events[0][2]["implementation_phase_id"]
            original_operation_path = operations / (original_phase + "-task.json")
            workflow.guard_path(original_operation_path, value)
            original_operation = agent.load_task(operations, original_phase, check_live_role=False)
            workflow.require(original_operation.get("role") == "implementer" and original_operation.get("host") == task.get("host")
                             and original_operation.get("role_sha256") == task.get("role_sha256"),
                             "Unstarted slice repair role differs from its original author")
            artifact_dir = root / repo / "slices" / slice_id / "repair" / identifier
            expected_task = {**original, "slice_author_phase_id": identifier, "evidence_dir": str(artifact_dir / "evidence"),
                             "findings": previous["review_path"], "round_dir": str(artifact_dir / "round")}
            workflow.require(artifact_task == expected_task, "Unstarted slice repair artifact task differs")
            prior[str(start_path)] = workflow.guarded_sha(start_path, value)
            last_end = workflow.timestamp(start["at"])
            last_source = source
            sealed.extend((*retired_paths, str(original_operation_path)))
            continue
        end = workflow.guarded_load(end_path, value)
        identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo, "slice_id": slice_id,
                    "phase_id": identifier, "phase": "review-fix", "action": "review-fix",
                    "previous_state_path": str(previous_path), "previous_state_sha256": workflow.guarded_sha(previous_path, value),
                    "round": previous["latest_review_round"], "agent_id": previous["author_agent_id"]}
        workflow.require(isinstance(start, dict) and isinstance(end, dict)
                         and all(start.get(key) == item and (end.get(key) == item or key == "agent_id" and end.get(key) is None)
                                 for key, item in identity.items())
                         and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                         and end.get("status") in {"blocked", "failed", "interrupted"}
                         and end.get("start_sha256") == workflow.guarded_sha(start_path, value)
                         and last_end <= workflow.timestamp(start["at"]) <= workflow.timestamp(end["at"]) <= workflow.timestamp(at),
                         "Invalid prior slice repair attempt")
        references = start.get("prior_repair_boundaries", {})
        workflow.require(isinstance(references, dict) and all(references.get(path) == digest for path, digest in prior.items()),
                         "Slice repair retry omits prior boundaries")
        start_source, end_source = start.get("repair_source", {}).get("manifest"), end.get("repair_source", {}).get("manifest")
        workflow.require(isinstance(start_source, dict) and isinstance(end_source, dict), "Missing slice repair source")
        if last_source is not None:
            workflow.require(workflow.state.same_source(last_source, start_source, workflow.repo_read_excludes(value, repo)),
                             "Slice repair retry did not resume its prior source")
        workflow.require(start.get("repair_recovery_path") == expected_recovery,
                         "Slice repair retry recovery binding differs")
        if expected_recovery is not None:
            workflow.require(start.get("repair_recovery_sha256") == workflow.guarded_sha(expected_recovery, value),
                             "Slice repair retry recovery changed")
        source_observation = start.get("slice_repair_source")
        workflow.require(isinstance(source_observation, dict) and source_observation == end.get("slice_repair_source")
                         and source_observation.get("repair_state") == {"path": str(previous_path),
                             "sha256": workflow.guarded_sha(previous_path, value)}, "Prior slice repair source differs")
        sealed.extend(binding.verify_historical(contract, value, repo, slice_id, source_observation, start["at"],
                                                workflow=workflow, partial_source=last_source))
        for boundary, source in ((start, start_source), (end, end_source)):
            workflow.require(set(source) == {"repo_path", "head", "files", "fingerprint"}
                             and isinstance(source.get("files"), dict)
                             and source.get("fingerprint") == workflow.state.digest(
                                 {key: source[key] for key in ("repo_path", "head", "files")})
                             and boundary.get("repair_source", {}).get("contract_sha256") == workflow.guarded_sha(contract, value),
                             "Invalid prior slice repair source")
        reference = source_observation["manifest"]
        names = workflow.state.PathNames(reference["repo_path"], workflow.repo_read_excludes(value, repo))
        reference_files, actual_files = names.files(reference["files"]), names.files(start_source["files"])
        workflow.require(start_source["repo_path"] == reference["repo_path"] and start_source["head"] == reference["head"]
                         and all(reference_files.get(key, workflow.state.MISSING) == content
                                 for key, content in actual_files.items()), "Prior slice repair start source differs")
        operation_paths = workflow.agent_operation_seals(str(contract), value, end)
        workflow.require(bool(operation_paths), "Prior slice repair operation evidence is missing")
        raw_path = operations / (identifier + "-task.json")
        workflow.guard_path(raw_path, value)
        raw = workflow.guarded_load(raw_path, value)
        workflow.require(isinstance(raw, dict) and isinstance(raw.get("locks"), list), "Invalid prior slice repair task")
        for path in [Path("/tmp"), value["repo_paths"][repo], raw.get("cwd"), raw.get("role_snapshot_path"),
                     raw.get("phase_start_path"), *(entry.get("path") for entry in raw["locks"] if isinstance(entry, dict)),
                     *(operations / (identifier + suffix) for suffix in (".lock", "-dispatch.json", "-task.json", "-role.json",
                        "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr"))]:
            workflow.require(isinstance(path, (str, Path)) and Path(path).is_absolute(), "Invalid prior repair operation path")
            workflow.guard_path(path, value)
        workflow.require(all(isinstance(entry, dict) and isinstance(entry.get("path"), str) for entry in raw["locks"]),
                         "Invalid prior repair lock")
        task = agent.load_task(operations, identifier, check_live_role=False)
        declaration, _ = agent.operation_journal.read(operations / (identifier + "-dispatch.json"))
        agent.validate_dispatch(task, declaration, start)
        workflow.require(task.get("role") == "implementer" and task.get("session_id") == previous["author_agent_id"]
                         and task.get("prompt", "").startswith(response.bound_prompt(value, repo, slice_id, previous_path,
                             previous, task_path, value["slice_schedules"][repo]["sha256"])),
                         "Prior slice repair dispatch differs from review")
        if number:
            prior_id = base if number == 1 else base + "-retry-" + str(number - 1)
            prior_end = boundary_path(contract, prior_id, value, workflow=workflow)
            marker = retry.reference_marker({"path": str(prior_end), "sha256": workflow.guarded_sha(prior_end, value)})
            workflow.require(task["prompt"].splitlines().count(marker) == 1, "Prior repair retry lacks its source attempt")
        observed = agent.inspect(operations, identifier, recorded_end=end)
        failure = observed_failure(observed, operations, identifier, agent_operation=agent)
        workflow.require(failure is not None, "Prior slice repair response is not a technical failure")
        artifact_task = workflow.guarded_load(task_path, value)
        slice_events = workflow.history(root / repo / "slices" / slice_id, value)
        workflow.require(slice_events and slice_events[0][2].get("implementation_task_path"),
                         "Prior slice repair lacks its original task")
        original_path = slice_events[0][2]["implementation_task_path"]
        workflow.guard_path(original_path, value)
        original = workflow.guarded_load(original_path, value)
        artifact_dir = root / repo / "slices" / slice_id / "repair" / identifier
        expected_task = {**original, "slice_author_phase_id": identifier, "evidence_dir": str(artifact_dir / "evidence"),
                         "findings": previous["review_path"], "round_dir": str(artifact_dir / "round")}
        workflow.require(artifact_task == expected_task, "Prior slice repair artifact task differs from review")
        changed = not workflow.state.same_source(start_source, end_source, workflow.repo_read_excludes(value, repo))
        workflow.require(not changed or end.get("agent_id") == previous["author_agent_id"],
                         "Partial repair author identity was not observed")
        expected_recovery = None
        if changed:
            checkpoint_path = root / repo / "slices" / slice_id / "repair" / identifier / "partial-checkpoint.json"
            workflow.guard_path(checkpoint_path, value)
            checkpoint_data = workflow.guarded_load(checkpoint_path, value)
            expected_checkpoint = checkpoint(value, repo, slice_id, previous_path, previous, identifier,
                                             start_path, start, end_source, workflow=workflow)
            workflow.require(isinstance(checkpoint_data, dict), "Missing partial repair checkpoint")
            expected_checkpoint["at"] = checkpoint_data.get("at")
            workflow.require(checkpoint_data == expected_checkpoint and end.get("checkpoint_path") == str(checkpoint_path)
                             and end.get("checkpoint_sha256") == workflow.guarded_sha(checkpoint_path, value)
                             and workflow.timestamp(start["at"]) <= workflow.timestamp(checkpoint_data["at"])
                             <= workflow.timestamp(end["at"]), "Invalid partial repair checkpoint")
            next_id = base + "-retry-" + str(number + 1)
            recovery_path = root / repo / "slices" / slice_id / "repair" / identifier / "recovery.json"
            workflow.guard_path(recovery_path, value)
            recovery_data = workflow.guarded_load(recovery_path, value)
            expected = recovery(value, repo, slice_id, identifier, next_id, previous, start_path, start, end_path, end,
                                workflow=workflow)
            workflow.require(isinstance(recovery_data, dict), "Missing partial repair recovery")
            expected["at"] = recovery_data.get("at")
            workflow.require(recovery_data == expected and workflow.timestamp(end["at"]) <= workflow.timestamp(recovery_data["at"])
                             <= workflow.timestamp(at), "Invalid partial repair recovery")
            tracked = workflow.scope_input(artifact_task["touched"], value)
            workflow.require(names.keys(recovery_data["changed_paths"]) <= names.keys(tracked),
                             "Partial repair includes unregistered paths")
            expected_recovery = str(recovery_path)
            sealed.extend((str(checkpoint_path), str(recovery_path)))
        else:
            workflow.require(not end.get("checkpoint_path"), "Unexpected unchanged repair checkpoint")
        prior.update({str(start_path): workflow.guarded_sha(start_path, value),
                      str(end_path): workflow.guarded_sha(end_path, value)})
        last_end = workflow.timestamp(end["at"])
        last_source = end_source
        sealed.extend((str(start_path), str(end_path), str(task_path), *operation_paths))
    return sealed, prior, last_source, expected_recovery
