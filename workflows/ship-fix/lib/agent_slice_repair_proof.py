"""Audit the observed author and handoff for a slice review repair."""

import importlib.util
from pathlib import Path
import re


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_repair_proof_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agent = load("agent_operation")
response = load("agent_slice_repair_result")
binding = load("slice_author_binding")
capsule_rules = load("capsule_rules")
retry = load("slice_repair_retry")
refresh = load("slice_followup_refresh")
repo_findings = load("slice_repo_repair_findings")


def validate(contract_path, value, repo, slice_id, previous_path, previous, request, final, *, workflow, slice_cache=None):
    contract, root = Path(contract_path), Path(contract_path).parent
    identifier = request.get("repair_phase_id")
    workflow.require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier),
                     "Invalid slice repair phase")
    directory = root / repo / "slices" / slice_id / "repair" / identifier
    evidence, rounds = directory / "evidence", directory / "round"
    task_path = root / "tasks" / (identifier + ".json")
    start_path, end_path = (root / "telemetry" / (identifier + suffix) for suffix in ("-start.json", "-end.json"))
    checkpoint = directory / "checkpoint.json"
    capsule = evidence / "capsules" / (identifier + ".json")
    sidecar, intent = capsule.with_name(identifier + ".manifest.json"), capsule.with_name(identifier + ".intent.json")
    operations = root / "operations"
    for path in (directory, evidence, rounds, task_path, start_path, end_path, checkpoint, capsule, sidecar, intent, operations):
        workflow.guard_path(path, value)
    workflow.require(request.get("slice_repair_task_path") == str(task_path)
                     and request.get("slice_repair_capsule_path") == str(capsule), "Slice repair artifact binding differs")
    start, end = workflow.guarded_load(start_path, value), workflow.guarded_load(end_path, value)
    identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo, "slice_id": slice_id,
                "phase_id": identifier, "phase": "review-fix", "action": "review-fix",
                "previous_state_path": str(previous_path), "previous_state_sha256": workflow.guarded_sha(previous_path, value),
                "round": previous["latest_review_round"], "agent_id": previous["author_agent_id"]}
    workflow.require(isinstance(start, dict) and isinstance(end, dict)
                     and all(start.get(key) == item and end.get(key) == item for key, item in identity.items())
                     and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                     and end.get("status") == "passed" and end.get("start_sha256") == workflow.guarded_sha(start_path, value)
                     and end.get("checkpoint_path") == str(checkpoint)
                     and end.get("checkpoint_sha256") == workflow.guarded_sha(checkpoint, value)
                     and workflow.timestamp(previous["at"]) <= workflow.timestamp(start["at"])
                     <= workflow.timestamp(end["at"]) <= workflow.timestamp(request["at"]),
                     "Slice repair phase does not bind the reviewed state and author")
    observation = start.get("slice_repair_source")
    workflow.require(isinstance(observation, dict) and observation == end.get("slice_repair_source")
                     and observation.get("repair_state") == {"path": str(previous_path),
                         "sha256": workflow.guarded_sha(previous_path, value)}, "Slice repair source binding differs")
    base = retry.base_identifier(previous_path, value, workflow=workflow)
    matched = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", identifier)
    workflow.require(identifier == base or matched is not None, "Slice repair phase ID differs from its reviewed state")
    retry_paths, prior, partial, recovery = retry.validate_chain(contract, value, repo, slice_id, previous_path, previous,
                                                                 int(matched.group(1)) if matched else 0,
                                                                 start["at"], workflow=workflow)
    workflow.require(start.get("repair_recovery_path") == recovery, "Slice repair recovery binding differs")
    if partial is not None:
        retry_source = start.get("repair_source", {}).get("manifest")
        workflow.require(isinstance(retry_source, dict) and workflow.state.same_source(partial, retry_source,
                                                    workflow.repo_read_excludes(value, repo)),
                         "Slice repair retry source differs from the prior attempt")
    if recovery is not None:
        workflow.require(start.get("repair_recovery_sha256") == workflow.guarded_sha(recovery, value),
                         "Slice repair recovery changed")
    source_paths = binding.verify_historical(contract, value, repo, slice_id, observation, start["at"],
                                             workflow=workflow, slice_cache=slice_cache, partial_source=partial)
    references = start.get("prior_repair_boundaries", {})
    workflow.require(isinstance(references, dict) and all(references.get(path) == digest for path, digest in prior.items()),
                     "Slice repair does not seal its prior attempts")
    end_source = end.get("repair_source")
    end_manifest = end_source.get("manifest") if isinstance(end_source, dict) else None
    workflow.require(isinstance(end_manifest, dict) and isinstance(end_manifest.get("files"), dict)
                     and set(end_manifest) == {"repo_path", "head", "files", "fingerprint"}
                     and end_source.get("contract_sha256") == workflow.guarded_sha(contract, value)
                     and end_manifest.get("fingerprint") == workflow.state.digest(
                         {key: end_manifest[key] for key in ("repo_path", "head", "files")})
                     and end_manifest.get("repo_path") == final.get("repo_path")
                     and end_manifest.get("head") == final.get("head"), "Slice repair end source is invalid")
    names = workflow.state.PathNames(final["repo_path"], workflow.repo_read_excludes(value, repo))
    ended_files, final_files = names.files(end_manifest["files"]), names.files(final["files"])
    workflow.require(all(key in ended_files and ended_files[key] == content for key, content in final_files.items()),
                     "Slice source changed after repair phase end")
    operation_paths = workflow.agent_operation_seals(str(contract), value, end)
    workflow.require(bool(operation_paths), "Slice repair operation evidence is missing")
    raw_path = operations / (identifier + "-task.json")
    workflow.guard_path(raw_path, value)
    raw = workflow.guarded_load(raw_path, value)
    workflow.require(isinstance(raw, dict) and isinstance(raw.get("locks"), list), "Invalid slice repair operation")
    for path in [Path("/tmp"), value["repo_paths"][repo], raw.get("cwd"), raw.get("role_snapshot_path"),
                 raw.get("phase_start_path"), *(entry.get("path") for entry in raw["locks"] if isinstance(entry, dict)),
                 *(operations / (identifier + suffix) for suffix in (".lock", "-dispatch.json", "-task.json", "-role.json",
                    "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr"))]:
        workflow.require(isinstance(path, (str, Path)) and Path(path).is_absolute(), "Invalid slice repair operation path")
        workflow.guard_path(path, value)
    workflow.require(all(isinstance(entry, dict) and isinstance(entry.get("path"), str) for entry in raw["locks"]),
                     "Invalid slice repair lock")
    task = agent.load_task(operations, identifier, check_live_role=False)
    declaration, _ = agent.operation_journal.read(operations / (identifier + "-dispatch.json"))
    agent.validate_dispatch(task, declaration, start)
    workflow.require(task.get("role") == "implementer" and task.get("session_id") == previous["author_agent_id"]
                     and task.get("prompt", "").startswith(response.bound_prompt(value, repo, slice_id, previous_path,
                         previous, task_path, observation["schedule_sha256"])), "Slice repair task differs from the review")
    if matched:
        number = int(matched.group(1))
        prior_id = base if number == 1 else base + "-retry-" + str(number - 1)
        prior_end = retry.boundary_path(contract, prior_id, value, workflow=workflow)
        marker = retry.retry.reference_marker({"path": str(prior_end), "sha256": workflow.guarded_sha(prior_end, value)})
        workflow.require(task["prompt"].splitlines().count(marker) == 1, "Slice repair retry lacks its source attempt")
    observed = agent.inspect(operations, identifier, recorded_end=end)
    workflow.require(observed.get("status") in {"result", "recovered-result"}
                     and observed.get("agent", {}).get("status") == "completed"
                     and observed["agent"].get("session_id") == previous["author_agent_id"],
                     "Slice repair author result is unavailable")
    handoff = response.decode(observed["agent"]["result"])
    workflow.require(handoff.get("status") == "done", "Slice repair has no completed handoff")
    applied, draft, matrix = response.handoff_paths(handoff, evidence, rounds, previous["latest_review_round"])
    workflow.require(str(applied) == request.get("applied_path") and draft != capsule
                     and (matrix is None or str(matrix) == request.get("matrix_path")), "Slice repair handoff differs")
    for path in (applied, draft, *([matrix] if matrix else [])):
        workflow.guard_path(path, value)
    refresh_context = None
    refresh_auth = None
    repo_applied = None
    integration_ref = observation.get("integration_context")
    if integration_ref is not None:
        reference = integration_ref["reservation"]
        integration_checkpoint = workflow.guarded_load(integration_ref["checkpoint"]["path"], value)
        authority = workflow.guarded_load(integration_checkpoint["authorization_path"], value)
        plan_gap = authority.get("kind") == "autonomous-slice-plan-gap-v1"
        failed_check = authority.get("kind") == "autonomous-slice-failed-check-v2"
        if failed_check:
            reserved = workflow.verify_failed_check_reservation_historical(contract, repo, reference["path"], reference["sha256"])
            workflow.require(integration_checkpoint.get("reservation_path") == reserved["path"]
                             and integration_checkpoint.get("reservation_sha256") == reserved["sha256"]
                             and reserved["reference"] == {"path": integration_checkpoint["authorization_path"],
                                                            "sha256": integration_checkpoint["authorization_sha256"]},
                             "Slice repair failed-check reservation differs")
        else:
            reserved = (workflow.verify_slice_plan_gap_reservation_historical(contract, repo, reference["path"], reference["sha256"],
                             observation["ready_state"]["path"]) if plan_gap else
                        workflow.verify_slice_repo_reservation_historical(contract, repo, reference["path"], reference["sha256"],
                                                                           observation["ready_state"]["path"]))
        if not plan_gap and not failed_check and any(slice_id in owners for owners in reserved["authorization"]["finding_slices"].values()):
            recorded_task = contract.parent / "tasks" / (identifier + "-repo-refresh.json")
            workflow.guard_path(recorded_task, value)
            refresh_all = workflow.guarded_load(recorded_task, value).get("repo_refresh_followup_all") is True
            refresh_context = refresh.context(contract, value, repo, slice_id, previous, identifier,
                                              workflow=workflow, reservation=reserved, refresh_all=refresh_all)
            refresh_auth = reserved["authorization"]
            workflow.require(task["prompt"].splitlines().count(refresh.prompt_marker(refresh_context)) == 1,
                             "Slice repair does not bind the repo finding refresh")
            repo_review = workflow.guarded_load(refresh_auth["review_path"], value)
            repo_applied = refresh.applied_path(handoff, refresh_context, repo_review["round"])
            workflow.require(str(repo_applied) == request.get("repo_finding_refresh_applied_path")
                             and refresh_context["task_path"] == request.get("repo_finding_refresh_task_path"),
                             "Repo finding refresh handoff differs")
            workflow.guard_path(repo_applied, value)
    if refresh_context is None:
        workflow.require(request.get("repo_finding_refresh_applied_path") is None
                         and request.get("repo_finding_refresh_task_path") is None,
                         "Unexpected repo finding refresh")
    applied_data = workflow.guarded_load(applied, value)
    applied_ids = {item.get("id") for item in applied_data.get("applied", []) if isinstance(item, dict)}
    for path in retry_paths:
        if Path(path).name == "recovery.json":
            recovered = workflow.guarded_load(path, value)
            workflow.require(set(recovered["finding_ids"]) <= applied_ids,
                             "Recovered slice findings were not applied")
    workflow.require(workflow.guarded_load(checkpoint, value) == response.checkpoint(identifier, previous["author_agent_id"],
        applied, draft, task_path, matrix, hash_file=lambda path: workflow.guarded_sha(path, value), repo_applied=repo_applied),
        "Slice repair checkpoint differs")
    artifact_task = workflow.guarded_load(task_path, value)
    history = workflow.history(root / repo / "slices" / slice_id, value)
    workflow.require(history and history[0][2].get("implementation_task_path"), "Slice repair lacks its original task")
    original_task_path = history[0][2]["implementation_task_path"]
    workflow.guard_path(original_task_path, value)
    original_task = workflow.guarded_load(original_task_path, value)
    original_phase = history[0][2].get("implementation_phase_id")
    workflow.require(isinstance(original_phase, str) and re.fullmatch(r"[A-Za-z0-9_-]+", original_phase),
                     "Slice repair original author operation is invalid")
    original_operation_path = operations / (original_phase + "-task.json")
    workflow.guard_path(original_operation_path, value)
    original_operation = agent.load_task(operations, original_phase, check_live_role=False)
    workflow.require(original_operation.get("role") == "implementer" and original_operation.get("host") == task.get("host")
                     and original_operation.get("role_sha256") == task.get("role_sha256"),
                     "Slice repair did not resume the original author role")
    item = workflow.selected_slice(value, repo, slice_id, value["slice_schedules"][repo]["path"])
    workflow.require(isinstance(artifact_task, dict)
                     and set(artifact_task) == {"contract", "repo", "repo_path", "baseline_dir", "touched", "write_scope",
                                                "evidence_dir", "slice_id", "slice_author_phase_id", "findings", "round_dir"}
                     and artifact_task.get("contract") == str(contract)
                     and artifact_task.get("repo") == repo and artifact_task.get("repo_path") == value["repo_paths"][repo]
                     and artifact_task.get("slice_id") == slice_id and artifact_task.get("write_scope") == item["write_scope"]
                     and artifact_task.get("touched") == original_task.get("touched")
                     and artifact_task.get("baseline_dir") == original_task.get("baseline_dir")
                     and artifact_task.get("slice_author_phase_id") == identifier
                     and artifact_task.get("findings") == previous["review_path"]
                     and artifact_task.get("round_dir") == str(rounds) and artifact_task.get("evidence_dir") == str(evidence),
                     "Slice repair artifact task differs from the review")
    refresh_paths = []
    if refresh_context is not None:
        source = workflow.manifest(value, repo, workflow.guarded_load(refresh_context["checkpoint_path"], value)["start_manifest"])
        workflow.require(workflow.scope_input(refresh_context["source_scope_path"], value) == sorted(source["files"]),
                         "Repo finding refresh source scope differs")
        expected_refresh = {**original_task, "slice_author_phase_id": identifier, "repo_refresh_phase_id": identifier,
            "evidence_dir": refresh_context["evidence_dir"], "findings": str(workflow.guarded_resolve(refresh_auth["review_path"], value)),
            "round_dir": refresh_context["round_dir"], "integration_checkpoint_path": refresh_context["checkpoint_path"],
            "integration_checkpoint_sha256": refresh_context["checkpoint_sha256"], "source_scope": refresh_context["source_scope_path"]}
        if refresh_context.get("refresh_all"):
            expected_refresh.update(repo_refresh_all=True, repo_refresh_followup_all=True)
        workflow.require(workflow.guarded_load(refresh_context["task_path"], value) == expected_refresh,
                         "Repo finding refresh task differs from the original author scope")
        refresh_paths = [refresh_context["task_path"], refresh_context["source_scope_path"],
                         *repo_findings.validate(value, repo, slice_id, refresh_auth, repo_applied, final, workflow=workflow,
                                                 historical_seals=request.get("artifact_hashes"),
                                                 final_refresh=refresh_context.get("refresh_all", False))]
    draft_data, capsule_data, intent_data = (workflow.guarded_load(path, value) for path in (draft, capsule, intent))
    manifest = workflow.state.checked_manifest(sidecar, loader=lambda path: workflow.guarded_load(path, value))
    capsule_rules.validate(draft_data, require=workflow.require)
    expected_intent = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
        "target": str(capsule), "written_by": previous["author_agent_id"], "source_fingerprint": manifest["fingerprint"], "draft": draft_data}
    expected_capsule = {**draft_data, "schema_version": 2, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
        "written_by": previous["author_agent_id"], "source_fingerprint": manifest["fingerprint"], "manifest_path": str(sidecar)}
    workflow.require(intent_data == expected_intent and capsule_data == expected_capsule, "Slice repair capsule differs")
    if previous.get("integration_path"):
        capsule_files = names.files(manifest["files"])
        workflow.require(manifest["head"] == final["head"] and set(capsule_files) == names.keys(previous["touched"])
                         and all(final_files.get(key, workflow.state.MISSING) == item for key, item in capsule_files.items()),
                         "Slice repair capsule source differs")
    else:
        workflow.state.match_source(manifest, final, workflow.repo_read_excludes(value, repo))
    return [str(start_path), str(end_path), str(task_path), str(original_task_path), str(original_operation_path), str(checkpoint), str(applied), str(draft), str(capsule),
            str(sidecar), str(intent), *([str(matrix)] if matrix else []), *operation_paths, *source_paths, *retry_paths,
            *refresh_paths]
