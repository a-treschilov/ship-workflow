"""Audit a slice plan-gap repair before allowing its lifecycle transition."""

import importlib.util
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_plan_gap_proof_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def validate(contract_path, value, repo, slice_id, previous_path, previous, request, final, *, workflow, slice_cache=None,
             details=None):
    """Require the real author, a safe full-source delta and an independently reviewable capsule."""
    contract, root = Path(contract_path), Path(contract_path).parent
    identifier = request.get("repair_phase_id")
    checkpoint_path = request.get("integration_path")
    workflow.require(isinstance(identifier, str) and isinstance(checkpoint_path, str), "Slice plan-gap phase is missing")
    checkpoint_path = Path(checkpoint_path)
    checkpoint_sha = workflow.guarded_sha(checkpoint_path, value)
    checkpoint = load("slice_plan_gap_checkpoint").verify_historical(contract, repo, slice_id, checkpoint_path,
        checkpoint_sha, workflow=workflow, slice_cache=slice_cache)
    workflow.require(checkpoint["mode"] == "repair" and checkpoint["previous_state_path"] == str(previous_path)
                     and checkpoint["previous_state_sha256"] == workflow.guarded_sha(previous_path, value)
                     and checkpoint["author_agent_id"] == previous.get("author_agent_id"),
                     "Slice plan-gap checkpoint differs from its accepted author")
    auth = load("slice_plan_gap_authorization").verify_historical(contract, repo, checkpoint["authorization_path"],
        checkpoint["authorization_sha256"], workflow=workflow, slice_cache=slice_cache)
    reservation = load("slice_plan_gap_reservation").verify_historical(contract, repo, checkpoint["reservation_path"],
        checkpoint["reservation_sha256"], auth["previous_state_path"], workflow=workflow, slice_cache=slice_cache)
    workflow.require(reservation["record"]["authorization_path"] == checkpoint["authorization_path"]
                     and reservation["record"]["authorization_sha256"] == checkpoint["authorization_sha256"],
                     "Slice plan-gap reservation differs from its authorization")
    retry = load("slice_plan_gap_retry")
    attempt = retry.attempt_number(identifier, checkpoint_sha)
    start_path, end_path = root / "telemetry" / (identifier + "-start.json"), root / "telemetry" / (identifier + "-end.json")
    task_path = root / "tasks" / (identifier + ".json")
    start, end = workflow.guarded_load(start_path, value), workflow.guarded_load(end_path, value)
    workflow.require(isinstance(start, dict) and isinstance(end, dict)
                     and workflow.timestamp(checkpoint["at"]) <= workflow.timestamp(start["at"])
                     <= workflow.timestamp(end["at"]) <= workflow.timestamp(request["at"]),
                     "Slice plan-gap phase has invalid timestamps")
    chain = retry.validate_chain(contract, value, repo, slice_id, checkpoint_path, checkpoint_sha, checkpoint,
                                 attempt, start["at"], workflow=workflow)
    operation = load("slice_plan_gap_operation")
    observed = operation.verify(contract, value, repo, slice_id, checkpoint_path, checkpoint_sha, checkpoint, auth,
                                start, end, task_path, workflow=workflow)
    if attempt:
        prior = retry.boundary_path(contract, retry.identifier(checkpoint_sha, attempt - 1), value, workflow=workflow)
        marker = load("agent_repair_retry").reference_marker({"path": str(prior),
                                                              "sha256": workflow.guarded_sha(prior, value)})
        prompt = observed["task"].get("prompt", "")
        workflow.require(prompt.splitlines().count(marker) == 1, "Slice plan-gap retry lacks its recorded predecessor")
        names = workflow.source_names(value, repo)
        pending = sorted(names.keys(chain["reconciled"]) - names.keys(chain["recognized"]))
        if pending:
            workflow.require(prompt.splitlines().count(retry.reconciliation_marker(pending)) == 1,
                             "Slice plan-gap retry lacks its reconciliation")
    journal = load("slice_plan_gap_journal").verify(contract, value, repo, slice_id, identifier, task_path,
                                                        end.get("slice_plan_gap_journal"), workflow=workflow)
    touched = request.get("touched", previous.get("touched"))
    workflow.require(isinstance(touched, list) and workflow.source_names(value, repo).keys(touched)
                     == workflow.source_names(value, repo).keys(journal["touched"]),
                     "Slice plan-gap touched scope differs from its author journal")
    changed = operation.verify_scoped_sources(contract, value, repo, checkpoint, start, end, final, touched,
                                               auth["write_scopes"][slice_id], workflow=workflow,
                                               expected_start=chain["source"])
    full = operation.verify_full_sources(contract, value, repo, slice_id, identifier, checkpoint_sha, start, end, final,
                                         touched, auth["write_scopes"][slice_id], workflow=workflow)
    if attempt:
        workflow.require(isinstance(chain["full_source"], dict)
                         and workflow.state.same_source(chain["full_source"], full["before"], workflow.repo_read_excludes(value, repo)),
                         "Slice plan-gap retry source changed before dispatch")
    directory = root / repo / "slices" / slice_id / "plan-gap-repair" / identifier
    evidence, handoff_path = directory / "evidence", directory / "checkpoint.json"
    expected_task = load("slice_plan_gap_dispatch").task_for(contract, value, repo, slice_id, identifier, checkpoint_path,
                                                               checkpoint_sha, auth, workflow=workflow)
    workflow.require(workflow.guarded_load(task_path, value) == expected_task
                     and request.get("slice_plan_gap_task_path") == str(task_path), "Slice plan-gap task changed")
    response = load("agent_slice_gate_result")
    draft, matrix = response.handoff_paths(observed["handoff"], evidence)
    workflow.require(end.get("checkpoint_path") == str(handoff_path)
                     and end.get("checkpoint_sha256") == workflow.guarded_sha(handoff_path, value)
                     and workflow.guarded_load(handoff_path, value) == response.checkpoint(identifier,
                         checkpoint["author_agent_id"], draft, task_path, matrix,
                         hash_file=lambda path: workflow.guarded_sha(path, value)), "Slice plan-gap handoff changed")
    workflow.require(workflow.scope_input(expected_task["source_scope"], value) == sorted(
        workflow.manifest(value, repo, checkpoint["start_manifest"])["files"]), "Slice plan-gap evidence scope changed")
    capsule = evidence / "capsules" / (identifier + ".json")
    sidecar, intent = capsule.with_name(identifier + ".manifest.json"), capsule.with_name(identifier + ".intent.json")
    workflow.require(request.get("slice_plan_gap_capsule_path") == str(capsule), "Slice plan-gap capsule is missing")
    draft_data, capsule_data, intent_data = (workflow.guarded_load(path, value) for path in (draft, capsule, intent))
    manifest = workflow.state.checked_manifest(sidecar, loader=lambda path: workflow.guarded_load(path, value))
    load("capsule_rules").validate(draft_data, require=workflow.require)
    expected_intent = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
        "target": str(capsule), "written_by": checkpoint["author_agent_id"], "source_fingerprint": manifest["fingerprint"], "draft": draft_data}
    expected_capsule = {**draft_data, "schema_version": 2, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
        "written_by": checkpoint["author_agent_id"], "source_fingerprint": manifest["fingerprint"], "manifest_path": str(sidecar)}
    workflow.require(intent_data == expected_intent and capsule_data == expected_capsule, "Slice plan-gap capsule differs")
    names = workflow.source_names(value, repo)
    capsule_scope = set(touched) | set(workflow.scope_input(expected_task["source_scope"], value))
    capsule_files, final_files = names.files(manifest["files"]), names.files(final["files"])
    workflow.require(manifest["head"] == final["head"] and set(capsule_files) == names.keys(capsule_scope)
                     and all(final_files.get(key, workflow.state.MISSING) == item for key, item in capsule_files.items()),
                     "Slice plan-gap capsule source differs")
    adoption_paths = load("slice_adoption_proof").validate(contract, value, repo, task_path, evidence, final, workflow=workflow)
    adopted = {workflow.guarded_load(path, value)["path"] for path in adoption_paths if Path(path).parent.name == "adoptions"}
    workflow.require(names.keys(chain["reconciled"]) <= names.keys(adopted | set(chain["recognized"])),
                     "Slice plan-gap did not adopt all reconciled changes")
    if details is not None:
        details["allowed_paths"] = list(journal["touched"])
    seals = [str(start_path), str(end_path), str(task_path), str(handoff_path), str(draft), str(capsule), str(sidecar),
             str(intent), str(checkpoint_path), checkpoint["authorization_path"], checkpoint["reservation_path"],
             checkpoint["start_manifest"], auth["routing_path"], auth["assessment_path"], expected_task["source_scope"],
             journal["initial_inventory"]["path"], *journal["journal_hashes"],
             *observed["operation_paths"], *adoption_paths, *chain["sealed_paths"]]
    for entry in journal["prepared"].values():
        seals.extend(entry["artifact_hashes"])
    if journal["initial_inventory"].get("kind") == "git":
        seals.append(journal["initial_inventory"]["baselines"]["path"])
    if matrix is not None:
        workflow.require(request.get("matrix_path") == str(matrix), "Slice plan-gap matrix differs from the handoff")
        seals.append(str(matrix))
    for path in seals:
        workflow.guard_path(path, value)
    return sorted(set(seals))
