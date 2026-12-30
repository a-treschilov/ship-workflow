"""Audit the original author's scoped repair of an attributed failed check."""

import importlib.util
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_failed_check_proof_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def validate(contract_path, value, repo, slice_id, previous_path, previous, request, final, *, workflow, slice_cache=None,
             details=None):
    """Verify the existing operation, original baseline and scoped source before transition."""
    contract, root = Path(contract_path), Path(contract_path).parent
    identifier, checkpoint_path = request.get("repair_phase_id"), request.get("integration_path")
    workflow.require(isinstance(identifier, str) and isinstance(checkpoint_path, str), "Failed-check repair phase is missing")
    checkpoint_path = Path(checkpoint_path)
    checkpoint_sha = workflow.guarded_sha(checkpoint_path, value)
    checkpoint = load("slice_failed_check_checkpoint").verify_historical(
        contract, repo, slice_id, checkpoint_path, checkpoint_sha, workflow=workflow, slice_cache=slice_cache)
    workflow.require(checkpoint["mode"] == "repair" and checkpoint["previous_state_path"] == str(previous_path)
                     and checkpoint["previous_state_sha256"] == workflow.guarded_sha(previous_path, value)
                     and checkpoint["author_agent_id"] == previous.get("author_agent_id"),
                     "Failed-check checkpoint differs from its accepted author")
    reservation = load("slice_failed_check_reservation").verify_historical(
        contract, repo, checkpoint["reservation_path"], checkpoint["reservation_sha256"])
    auth = reservation["authorization"]
    workflow.require(reservation["reference"]["path"] == checkpoint["authorization_path"]
                     and reservation["reference"]["sha256"] == checkpoint["authorization_sha256"],
                     "Failed-check reservation differs from its authorization")
    retry = load("slice_failed_check_retry")
    attempt = retry.attempt_number(identifier, checkpoint_sha)
    prior = retry.validate_prior(contract, value, repo, slice_id, checkpoint_path, checkpoint_sha, checkpoint, attempt,
                                 workflow=workflow, journal=load("operation_journal"), agent=load("agent_operation"),
                                 live=False)
    start_path, end_path = root / "telemetry" / (identifier + "-start.json"), root / "telemetry" / (identifier + "-end.json")
    task_path = root / "tasks" / (identifier + ".json")
    start, end = workflow.guarded_load(start_path, value), workflow.guarded_load(end_path, value)
    prior["sealed_paths"].extend(retry.verify_retry_start(contract, value, repo, slice_id, identifier, checkpoint_sha,
                                                         start, prior, workflow=workflow, live=False))
    workflow.require(workflow.timestamp(checkpoint["at"]) <= workflow.timestamp(start["at"])
                     <= workflow.timestamp(end["at"]) <= workflow.timestamp(request["at"]),
                     "Failed-check author phase has invalid timestamps")
    operation = load("slice_plan_gap_operation")
    observed = operation.verify(contract, value, repo, slice_id, checkpoint_path, checkpoint_sha, checkpoint, auth,
                                start, end, task_path, workflow=workflow)
    if attempt:
        marker, *_ = load("slice_plan_gap_preintent").paths(contract, retry.identifier(checkpoint_sha, attempt - 1))
        reference = load("agent_repair_retry").reference_marker(
            {"path": str(marker), "sha256": workflow.guarded_sha(marker, value)})
        workflow.require(observed["task"].get("prompt", "").splitlines().count(reference) == 1,
                         "Failed-check retry omits its predecessor")
    journal = load("slice_plan_gap_journal").verify(contract, value, repo, slice_id, identifier, task_path,
                                                     end.get("slice_failed_check_journal"), workflow=workflow)
    touched = request.get("touched", previous.get("touched"))
    names = workflow.source_names(value, repo)
    workflow.require(isinstance(touched, list) and names.keys(touched) == names.keys(journal["touched"]),
                     "Failed-check touched scope differs from its author journal")
    operation.verify_scoped_sources(contract, value, repo, checkpoint, start, end, final, touched,
                                    auth["write_scopes"][slice_id], workflow=workflow)
    operation.verify_full_sources(contract, value, repo, slice_id, identifier, checkpoint_sha, start, end, final,
                                  touched, auth["write_scopes"][slice_id], workflow=workflow,
                                  end_inventory_field="slice_failed_check_end_inventory")
    task = load("slice_failed_check_dispatch").task_for(contract, value, repo, slice_id, identifier, checkpoint_path,
                                                          checkpoint_sha, auth, workflow=workflow)
    workflow.require(workflow.guarded_load(task_path, value) == task
                     and request.get("slice_failed_check_task_path") == str(task_path), "Failed-check task changed")
    evidence = Path(task["evidence_dir"])
    response = load("agent_slice_gate_result")
    draft, matrix = response.handoff_paths(observed["handoff"], evidence)
    handoff_path = evidence.parent / "checkpoint.json"
    workflow.require(end.get("checkpoint_path") == str(handoff_path)
                     and end.get("checkpoint_sha256") == workflow.guarded_sha(handoff_path, value)
                     and workflow.guarded_load(handoff_path, value) == response.checkpoint(
                         identifier, checkpoint["author_agent_id"], draft, task_path, matrix,
                         hash_file=lambda path: workflow.guarded_sha(path, value)), "Failed-check handoff changed")
    workflow.require(workflow.scope_input(task["source_scope"], value) == sorted(
        workflow.manifest(value, repo, checkpoint["start_manifest"])["files"]), "Failed-check evidence scope changed")
    capsule = evidence / "capsules" / (identifier + ".json")
    sidecar, intent = capsule.with_name(identifier + ".manifest.json"), capsule.with_name(identifier + ".intent.json")
    workflow.require(request.get("slice_failed_check_capsule_path") == str(capsule), "Failed-check capsule is missing")
    draft_data, capsule_data, intent_data = (workflow.guarded_load(path, value) for path in (draft, capsule, intent))
    manifest = workflow.state.checked_manifest(sidecar, loader=lambda path: workflow.guarded_load(path, value))
    load("capsule_rules").validate(draft_data, require=workflow.require)
    expected_intent = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
        "target": str(capsule), "written_by": checkpoint["author_agent_id"], "source_fingerprint": manifest["fingerprint"], "draft": draft_data}
    expected_capsule = {**draft_data, "schema_version": 2, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
        "written_by": checkpoint["author_agent_id"], "source_fingerprint": manifest["fingerprint"], "manifest_path": str(sidecar)}
    workflow.require(intent_data == expected_intent and capsule_data == expected_capsule, "Failed-check capsule differs")
    capsule_scope = set(touched) | set(workflow.scope_input(task["source_scope"], value))
    capsule_files, final_files = names.files(manifest["files"]), names.files(final["files"])
    workflow.require(manifest["head"] == final["head"] and set(capsule_files) == names.keys(capsule_scope)
                     and all(final_files.get(key, workflow.state.MISSING) == item for key, item in capsule_files.items()),
                     "Failed-check capsule source differs")
    if details is not None:
        details["allowed_paths"] = list(auth["write_scopes"][slice_id])
    seals = [str(start_path), str(end_path), str(task_path), str(handoff_path), str(draft), str(capsule), str(sidecar),
             str(intent), str(checkpoint_path), checkpoint["authorization_path"], checkpoint["reservation_path"],
             checkpoint["start_manifest"], auth["attribution_path"], task["source_scope"],
             journal["initial_inventory"]["path"], *journal["journal_hashes"], *observed["operation_paths"],
             *prior["sealed_paths"]]
    for entry in journal["prepared"].values():
        seals.extend(entry["artifact_hashes"])
    if journal["initial_inventory"].get("kind") == "git":
        seals.append(journal["initial_inventory"]["baselines"]["path"])
    if matrix is not None:
        workflow.require(request.get("matrix_path") == str(matrix), "Failed-check matrix differs from the handoff")
        seals.append(str(matrix))
    for path in seals:
        workflow.guard_path(path, value)
    return sorted(set(seals))
