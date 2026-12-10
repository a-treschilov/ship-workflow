"""Audit the observed original-author operation for a repo-review slice repair."""

import importlib.util
from pathlib import Path
import re


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_repo_repair_proof_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agent = load("agent_operation")
response = load("agent_slice_repair_result")
findings = load("slice_repo_repair_findings")
authorization = load("slice_repo_repair_authorization")
dispatch = load("slice_repo_repair_dispatch")
capsule_rules = load("capsule_rules")
adoption = load("slice_adoption_proof")
reservation = load("slice_repo_repair_reservation")
retry = load("slice_repo_repair_retry")
final_refresh = load("slice_repo_final_refresh")
reconciliation = load("slice_repo_scope_reconciliation")
git_inventory = load("git_slice_inventory")


def validate(contract_path, value, repo, slice_id, previous_path, previous, request, final, *, workflow, slice_cache=None,
             details=None):
    """Recheck actual phase, session, handoff and capsule against immutable history."""
    contract, root = Path(contract_path), Path(contract_path).parent
    identifier = request.get("repair_phase_id")
    workflow.require(isinstance(identifier, str) and re.fullmatch(r"auto-slice-repo-repair-[0-9a-f]{64}(?:-retry-[1-9][0-9]*)?", identifier),
                     "Invalid slice repo repair phase")
    directory = root / repo / "slices" / slice_id / "repo-review-repair" / identifier
    evidence, task_path = directory / "evidence", root / "tasks" / (identifier + ".json")
    handoff_path = directory / "handoff.json"
    start_path, end_path = (root / "telemetry" / (identifier + suffix) for suffix in ("-start.json", "-end.json"))
    operation = root / "operations" / (identifier + "-task.json")
    capsule = evidence / "capsules" / (identifier + ".json")
    sidecar, intent = capsule.with_name(identifier + ".manifest.json"), capsule.with_name(identifier + ".intent.json")
    for path in (directory, evidence, task_path, handoff_path, start_path, end_path, operation, capsule, sidecar, intent):
        workflow.guard_path(path, value)
    workflow.require(request.get("slice_repo_repair_task_path") == str(task_path)
                     and request.get("slice_repo_repair_capsule_path") == str(capsule),
                     "Slice repo repair artifact binding differs")
    start, end = workflow.guarded_load(start_path, value), workflow.guarded_load(end_path, value)
    reference = request.get("integration_path")
    workflow.require(isinstance(reference, str), "Slice repo repair checkpoint is missing")
    checkpoint_path = Path(reference)
    workflow.guard_path(checkpoint_path, value)
    checkpoint_sha = workflow.guarded_sha(checkpoint_path, value)
    saved = workflow.guarded_load(checkpoint_path, value)
    workflow.require(isinstance(saved, dict) and saved.get("mode") == "repair", "Invalid slice repo repair checkpoint")
    attempt = retry.attempt_number(identifier, checkpoint_sha)
    workflow.require(attempt <= value["autonomy"]["technical_retries"] + value["autonomy"].get("scope_reconciliation_retries", 0),
                     "Slice repo repair retry budget exceeded")
    retry_details = {}
    retry_paths, retry_source = retry.validate_chain(contract, value, repo, slice_id, checkpoint_path, checkpoint_sha,
        saved, attempt, request["at"], workflow=workflow, slice_cache=slice_cache, details=retry_details)
    auth_path, auth_sha = saved.get("authorization_path"), saved.get("authorization_sha256")
    workflow.require(isinstance(auth_path, str) and isinstance(auth_sha, str), "Integration authorization is missing")
    auth = authorization.verify_historical(contract, repo, auth_path, auth_sha, workflow=workflow, slice_cache=slice_cache)
    workflow.require(saved.get("slice_id") == slice_id and saved.get("previous_state_path") == str(previous_path)
                     and saved.get("previous_state_sha256") == workflow.guarded_sha(previous_path, value)
                     and saved.get("author_agent_id") == previous.get("author_agent_id")
                     and saved.get("user_authorization") == auth["user_authorization"]
                     and slice_id in auth["edit_paths"], "Integration checkpoint differs from its approved slice")
    observed_start = start.get("slice_integration_source") if isinstance(start, dict) else None
    workflow.require(isinstance(observed_start, dict) and isinstance(observed_start.get("reservation_path"), str)
                     and isinstance(observed_start.get("reservation_sha256"), str),
                     "Slice repo repair reservation observation is missing")
    reserved = reservation.verify_historical(contract, repo, observed_start["reservation_path"],
        observed_start["reservation_sha256"], auth["previous_state_path"], workflow=workflow, slice_cache=slice_cache)
    workflow.require(reserved["record"]["authorization_path"] == auth_path
                     and reserved["record"]["authorization_sha256"] == auth_sha,
                     "Slice repo repair reservation differs from its authorization")
    writers = [item for item in auth["execution_order"] if item in auth["edit_paths"]]
    final_context = (final_refresh.context(contract, value, repo, slice_id, identifier, saved, checkpoint_path,
                                           checkpoint_sha, reserved, workflow=workflow)
                     if len(writers) > 1 and writers[-1] == slice_id else None)
    observation = {"path": reference, "sha256": checkpoint_sha, "author_agent_id": saved["author_agent_id"],
                   "previous_state_path": saved["previous_state_path"], "previous_state_sha256": saved["previous_state_sha256"],
                   "start_manifest": saved["start_manifest"], "start_manifest_sha256": saved["start_manifest_sha256"],
                   "authorization_path": auth_path, "authorization_sha256": auth_sha,
                   "reservation_path": reserved["path"], "reservation_sha256": reserved["sha256"]}
    identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo, "slice_id": slice_id,
                "phase_id": identifier, "phase": "review-fix", "action": "integration-fix",
                "previous_state_path": str(previous_path), "previous_state_sha256": workflow.guarded_sha(previous_path, value),
                "integration_checkpoint_path": reference, "integration_checkpoint_sha256": checkpoint_sha,
                "round": previous["latest_review_round"], "agent_id": previous["author_agent_id"]}
    workflow.require(isinstance(start, dict) and isinstance(end, dict)
                     and all(start.get(key) == item and end.get(key) == item for key, item in identity.items())
                     and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                     and end.get("status") == "passed" and end.get("start_sha256") == workflow.guarded_sha(start_path, value)
                     and start.get("slice_integration_source") == end.get("slice_integration_source") == observation
                     and end.get("checkpoint_path") == str(handoff_path)
                     and end.get("checkpoint_sha256") == workflow.guarded_sha(handoff_path, value)
                     and workflow.timestamp(saved["at"]) <= workflow.timestamp(start["at"])
                     <= workflow.timestamp(end["at"]) <= workflow.timestamp(request["at"]),
                     "Slice repo repair phase is not bound to the original author and checkpoint")
    if start.get("slice_integration_inventory") is not None:
        workflow.require(end.get("slice_integration_inventory") == start["slice_integration_inventory"],
                         "Integration inventory changed during the phase")
        reconciliation.verify_observation(start["slice_integration_inventory"], value, repo, slice_id, identifier,
            workflow.guarded_sha(contract, value), checkpoint_sha, workflow=workflow)
    else:
        workflow.require(end.get("slice_integration_inventory") is None, "Unexpected integration inventory")
    if start.get("slice_git_integration_inventory") is not None:
        workflow.require(end.get("slice_git_integration_inventory") == start["slice_git_integration_inventory"],
                         "Git integration inventory changed during the phase")
        git_inventory.verify_observation(start["slice_git_integration_inventory"], value, repo, slice_id, identifier,
                                         contract, checkpoint_sha, workflow=workflow)
    else:
        workflow.require(end.get("slice_git_integration_inventory") is None, "Unexpected Git integration inventory")
    prior_boundaries = start.get("prior_repair_boundaries", {})
    workflow.require(isinstance(prior_boundaries, dict), "Invalid integration retry boundary bindings")
    for number in range(attempt):
        prior_id = retry.identifier(checkpoint_sha, number)
        boundary = retry.boundary_path(contract, prior_id, value, workflow=workflow)
        suffixes = ("-start.json",) if boundary.parent == root / "operations" else ("-start.json", "-end.json")
        for suffix in suffixes:
            path = root / "telemetry" / (prior_id + suffix)
            workflow.require(prior_boundaries.get(str(path)) == workflow.guarded_sha(path, value),
                             "Integration retry does not seal a previous phase")
    initial = workflow.manifest(value, repo, saved["start_manifest"])
    workflow.require(workflow.guarded_sha(saved["start_manifest"], value) == saved["start_manifest_sha256"],
                     "Slice repo repair starting source changed")
    begin = start.get("repair_source", {}).get("manifest")
    ended = end.get("repair_source", {}).get("manifest")
    workflow.require(isinstance(begin, dict) and isinstance(ended, dict), "Slice repo repair source observation is missing")
    for boundary, source in ((start, begin), (end, ended)):
        workflow.require(set(source) == {"repo_path", "head", "files", "fingerprint"}
                         and isinstance(source.get("files"), dict) and source.get("repo_path") == initial["repo_path"]
                         and source.get("fingerprint") == workflow.state.digest(
                             {key: source[key] for key in ("repo_path", "head", "files")})
                         and boundary.get("repair_source", {}).get("contract_sha256") == workflow.guarded_sha(contract, value)
                         and workflow.timestamp(boundary["at"]) <= workflow.timestamp(boundary["repair_source"]["observed_at"]),
                         "Invalid slice repo repair source observation")
    names = workflow.source_names(value, repo)
    if start.get("slice_integration_inventory") is not None:
        reconciliation.match_scoped(start["slice_integration_inventory"]["source"], begin, names, workflow=workflow)
    if start.get("slice_git_integration_inventory") is not None:
        reconciliation.match_scoped(start["slice_git_integration_inventory"]["source"], begin, names, workflow=workflow)
    begin_files, end_files, final_files = (names.files(item["files"]) for item in (begin, ended, final))
    retry_files = names.files(retry_source["files"])
    workflow.require(begin.get("head") == initial.get("head") == ended.get("head") == final.get("head")
                     and all(begin_files.get(key, workflow.state.MISSING) == retry_files.get(key, workflow.state.MISSING)
                             for key in names.keys(retry_source["files"]))
                     and all(end_files.get(key, workflow.state.MISSING) == item for key, item in final_files.items()),
                     "Slice repo repair observed source differs from its checkpoint or final source")
    operation_paths = workflow.agent_operation_seals(str(contract), value, end)
    workflow.require(bool(operation_paths), "Slice repo repair operation evidence is missing")
    task = agent.load_task(root / "operations", identifier, check_live_role=False)
    declaration = workflow.guarded_load(root / "operations" / (identifier + "-dispatch.json"), value)
    agent.validate_dispatch(task, declaration, start)
    original_history = workflow.history(root / repo / "slices" / slice_id, value)
    workflow.require(original_history and original_history[0][2].get("implementation_task_path"),
                     "Slice repo repair lacks its original task")
    original_task_path = original_history[0][2]["implementation_task_path"]
    original_phase = original_history[0][2].get("implementation_phase_id")
    workflow.require(isinstance(original_phase, str), "Slice repo repair lacks its original author operation")
    agent.operation_journal.validate_identifier(original_phase)
    original_operation_path = root / "operations" / (original_phase + "-task.json")
    workflow.guard_path(original_operation_path, value)
    original_operation = agent.load_task(root / "operations", original_phase, check_live_role=False)
    review = workflow.guarded_load(auth["review_path"], value)
    prefix = dispatch.bound_prompt(value, repo, slice_id, checkpoint_path, checkpoint_sha, saved, auth, review, workflow=workflow)
    workflow.require(task.get("role") == original_operation.get("role") == "implementer"
                     and task.get("host") == original_operation.get("host")
                     and task.get("role_sha256") == original_operation.get("role_sha256")
                     and task.get("session_id") == previous["author_agent_id"]
                     and task.get("prompt", "").startswith(prefix), "Slice repo repair task differs from the original author")
    pending, recognized, reconciled = [], [], []
    if attempt:
        prior_end = retry.boundary_path(contract, retry.identifier(checkpoint_sha, attempt - 1), value, workflow=workflow)
        marker = retry.common.reference_marker({"path": str(prior_end), "sha256": workflow.guarded_sha(prior_end, value)})
        workflow.require(task["prompt"].splitlines().count(marker) == 1, "Slice repo repair retry lacks its predecessor")
        reconciled, recognized = retry_details["reconciled"], retry_details["recognized"]
        pending = sorted(names.keys(reconciled) - names.keys(recognized))
        if pending:
            workflow.require(task["prompt"].splitlines().count(reconciliation.prompt_marker(pending)) == 1,
                             "Slice repo repair retry lacks its reconciliation")
    observed = agent.inspect(root / "operations", identifier, recorded_end=end)
    workflow.require(observed.get("status") in {"result", "recovered-result"}
                     and observed.get("agent", {}).get("status") == "completed"
                     and observed["agent"].get("session_id") == previous["author_agent_id"],
                     "Slice repo repair author result is unavailable")
    handoff = response.decode(observed["agent"]["result"])
    workflow.require(handoff.get("status") == "done", "Slice repo repair handoff is incomplete")
    review_round = review["round"]
    applied, draft, matrix = response.handoff_paths(handoff, evidence, directory / "round", review_round)
    final_applied = None
    if final_context is not None:
        workflow.require(task["prompt"].splitlines().count(final_refresh.prompt_marker(final_context)) == 1,
                         "Slice repair does not bind final repo evidence")
        final_applied = final_refresh.applied_path(handoff, final_context, review_round)
        workflow.require(str(final_applied) == request.get("repo_final_refresh_applied_path")
                         and final_context["task_path"] == request.get("repo_final_refresh_task_path"),
                         "Final repo refresh handoff differs")
        workflow.guard_path(final_applied, value)
    else:
        workflow.require(request.get("repo_final_refresh_applied_path") is None
                         and request.get("repo_final_refresh_task_path") is None,
                         "Unexpected final repo refresh")
    for path in (applied, draft, *([matrix] if matrix else [])):
        workflow.guard_path(path, value)
    workflow.require(str(applied) == request.get("slice_repo_repair_applied_path") and draft != capsule
                     and (matrix is None or str(matrix) == request.get("matrix_path")),
                     "Slice repo repair handoff differs")
    workflow.require(workflow.guarded_load(handoff_path, value) == response.checkpoint(identifier, previous["author_agent_id"],
        applied, draft, task_path, matrix, hash_file=lambda path: workflow.guarded_sha(path, value), repo_applied=final_applied),
        "Slice repo repair handoff changed")
    finding_paths = findings.validate(value, repo, slice_id, auth, applied, final, workflow=workflow,
                                     historical_seals=request.get("artifact_hashes"))
    original_task = workflow.guarded_load(original_task_path, value)
    artifact_task = workflow.guarded_load(task_path, value)
    expected_task = {**original_task, "slice_author_phase_id": identifier, "evidence_dir": str(evidence),
                     "findings": str(workflow.guarded_resolve(auth["review_path"], value)), "round_dir": str(directory / "round"),
                     "source_scope": str(directory / "source-scope.json"),
                     "integration_checkpoint_path": reference, "integration_checkpoint_sha256": checkpoint_sha}
    workflow.require(artifact_task == expected_task, "Slice repo repair artifact task differs from the original")
    final_paths = []
    if final_context is not None:
        expected_final = {**original_task, "slice_author_phase_id": identifier, "repo_refresh_phase_id": identifier,
            "repo_refresh_all": True, "evidence_dir": final_context["evidence_dir"],
            "findings": str(workflow.guarded_resolve(auth["review_path"], value)), "round_dir": final_context["round_dir"],
            "integration_checkpoint_path": str(checkpoint_path), "integration_checkpoint_sha256": checkpoint_sha,
            "source_scope": final_context["source_scope_path"]}
        workflow.require(workflow.guarded_load(final_context["task_path"], value) == expected_final
                         and workflow.scope_input(final_context["source_scope_path"], value) == sorted(initial["files"]),
                         "Final repo refresh task differs from its approved scope")
        final_paths = [final_context["task_path"], final_context["source_scope_path"],
                       *findings.validate(value, repo, slice_id, auth, final_applied, final, workflow=workflow,
                                          historical_seals=request.get("artifact_hashes"), final_refresh=True)]
    workflow.require(workflow.scope_input(expected_task["source_scope"], value) == sorted(initial["files"]),
                     "Slice repo repair evidence scope changed")
    draft_data, capsule_data, intent_data = (workflow.guarded_load(path, value) for path in (draft, capsule, intent))
    manifest = workflow.state.checked_manifest(sidecar, loader=lambda path: workflow.guarded_load(path, value))
    capsule_rules.validate(draft_data, require=workflow.require)
    expected_intent = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
        "target": str(capsule), "written_by": previous["author_agent_id"], "source_fingerprint": manifest["fingerprint"], "draft": draft_data}
    expected_capsule = {**draft_data, "schema_version": 2, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
        "written_by": previous["author_agent_id"], "source_fingerprint": manifest["fingerprint"], "manifest_path": str(sidecar)}
    workflow.require(intent_data == expected_intent and capsule_data == expected_capsule, "Slice repo repair capsule differs")
    adoption_paths = adoption.validate(contract, value, repo, task_path, evidence, final, workflow=workflow)
    adopted = {workflow.guarded_load(path, value)["path"] for path in adoption_paths
               if Path(path).parent.name == "adoptions"}
    workflow.require(names.keys(pending) <= names.keys(adopted | set(recognized)),
                     "Slice repo repair did not adopt all reconciled changes")
    requested_touched = request.get("touched", previous["touched"])
    workflow.require(isinstance(requested_touched, list), "Slice repo repair touched scope is invalid")
    additions = names.keys(requested_touched) - names.keys(previous["touched"])
    workflow.require(additions <= names.keys(reconciled) and additions <= names.keys(adopted | set(recognized)),
                     "Slice repo repair added an unverified path")
    capsule_scope = set(requested_touched)
    capsule_scope.update(workflow.scope_input(expected_task["source_scope"], value))
    capsule_files = names.files(manifest["files"])
    workflow.require(manifest["head"] == final["head"] and set(capsule_files) == names.keys(capsule_scope)
                     and all(final_files.get(key, workflow.state.MISSING) == item for key, item in capsule_files.items()),
                     "Slice repo repair capsule source differs")
    if details is not None:
        details["reconciled"] = reconciled
    return [str(start_path), str(end_path), str(task_path), str(original_task_path), str(original_operation_path),
            str(handoff_path), str(draft), str(capsule), str(sidecar), str(intent), str(checkpoint_path), auth_path,
            saved["start_manifest"], auth["routing_path"], auth["review_path"], *([str(matrix)] if matrix else []),
            reserved["path"], expected_task["source_scope"], *finding_paths, *final_paths, *operation_paths, *adoption_paths, *retry_paths]
