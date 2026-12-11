"""Audit the observed author operation for a reserved slice gate repair."""

import importlib.util
from pathlib import Path
import re


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_gate_proof_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agent = load("agent_operation")
response = load("agent_slice_gate_result")
binding = load("slice_author_binding")
capsule_rules = load("capsule_rules")
retry = load("slice_gate_retry")
adoption = load("slice_adoption_proof")


def validate_capsule_source(manifest, final, touched, *, workflow, names, integration, read_excludes):
    if not integration:
        workflow.state.match_source(manifest, final, read_excludes)
        return
    capsule_files, final_files = names.files(manifest["files"]), names.files(final["files"])
    workflow.require(manifest["repo_path"] == final["repo_path"] and manifest["head"] == final["head"]
                     and set(capsule_files) == names.keys(touched)
                     and all(final_files.get(key, workflow.state.MISSING) == item for key, item in capsule_files.items()),
                     "Slice gate repair capsule source differs")


def validate(contract_path, value, repo, slice_id, previous_path, previous, request, final, *, workflow, slice_cache=None):
    contract, root = Path(contract_path), Path(contract_path).parent
    identifier = request.get("repair_phase_id")
    workflow.require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier),
                     "Invalid slice gate repair phase")
    operations = root / "operations"
    directory = root / repo / "slices" / slice_id / "gate-repair" / identifier
    evidence = directory / "evidence"
    task_path, checkpoint = root / "tasks" / (identifier + ".json"), directory / "checkpoint.json"
    start_path, end_path = (root / "telemetry" / (identifier + suffix) for suffix in ("-start.json", "-end.json"))
    capsule = evidence / "capsules" / (identifier + ".json")
    sidecar, intent = capsule.with_name(identifier + ".manifest.json"), capsule.with_name(identifier + ".intent.json")
    for path in (operations, directory, evidence, task_path, checkpoint, start_path, end_path, capsule, sidecar, intent):
        workflow.guard_path(path, value)
    workflow.require(request.get("slice_gate_task_path") == str(task_path)
                     and request.get("slice_gate_capsule_path") == str(capsule), "Slice gate repair artifacts differ")
    start, end = workflow.guarded_load(start_path, value), workflow.guarded_load(end_path, value)
    workflow.require(isinstance(start, dict) and isinstance(end, dict), "Invalid slice gate repair phase")
    identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo, "slice_id": slice_id,
                "phase_id": identifier, "phase": "gate-fix", "action": "gate-fix",
                "previous_state_path": str(previous_path), "previous_state_sha256": workflow.guarded_sha(previous_path, value),
                "agent_id": previous["author_agent_id"]}
    workflow.require(all(start.get(key) == item and end.get(key) == item for key, item in identity.items())
                     and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                     and end.get("status") == "passed" and end.get("start_sha256") == workflow.guarded_sha(start_path, value)
                     and end.get("checkpoint_path") == str(checkpoint)
                     and end.get("checkpoint_sha256") == workflow.guarded_sha(checkpoint, value)
                     and workflow.timestamp(previous["at"]) <= workflow.timestamp(start["at"])
                     <= workflow.timestamp(end["at"]) <= workflow.timestamp(request["at"]),
                     "Slice gate repair phase does not bind its predecessor and author")
    observation = start.get("slice_repair_source")
    workflow.require(isinstance(observation, dict) and observation == end.get("slice_repair_source")
                     and observation.get("repair_state") == {"path": str(previous_path),
                         "sha256": workflow.guarded_sha(previous_path, value)}
                     and observation.get("ready_state") == {"path": start.get("gate_reservation_state_path"),
                         "sha256": start.get("gate_reservation_state_sha256")}
                     and all(start.get(key) == end.get(key) for key in ("gate_reservation_state_path", "gate_reservation_state_sha256")),
                     "Slice gate repair source binding differs")
    base = "auto-slice-gate-fix-" + observation["ready_state"]["sha256"]
    match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", identifier)
    workflow.require(identifier == base or match is not None, "Invalid slice gate repair attempt")
    retry_paths, prior, partial, recovery, allowed, pending_adoptions, report = retry.validate_chain(contract, value, repo, slice_id, previous_path, previous,
        observation["ready_state"]["path"], int(match.group(1)) if match else 0, start["at"], workflow=workflow)
    workflow.require(start.get("repair_recovery_path") == recovery, "Slice gate repair recovery differs")
    if recovery is not None:
        workflow.require(start.get("repair_recovery_sha256") == workflow.guarded_sha(recovery, value),
                         "Slice gate repair recovery changed")
    boundaries = start.get("prior_repair_boundaries", {})
    workflow.require(isinstance(boundaries, dict) and all(boundaries.get(path) == digest for path, digest in prior.items()),
                     "Slice gate repair does not seal its prior attempts")
    source_paths = binding.verify_historical(contract, value, repo, slice_id, observation, start["at"],
                                             workflow=workflow, slice_cache=slice_cache, partial_source=partial,
                                             allowed_touched=allowed)
    end_source = end.get("repair_source")
    end_manifest = end_source.get("manifest") if isinstance(end_source, dict) else None
    workflow.require(isinstance(end_manifest, dict) and set(end_manifest) == {"repo_path", "head", "files", "fingerprint"}
                     and isinstance(end_manifest.get("files"), dict) and end_source.get("contract_sha256") == workflow.guarded_sha(contract, value)
                     and end_manifest.get("fingerprint") == workflow.state.digest(
                         {key: end_manifest[key] for key in ("repo_path", "head", "files")})
                     and end_manifest.get("repo_path") == final.get("repo_path") and end_manifest.get("head") == final.get("head"),
                     "Slice gate repair end source is invalid")
    names = workflow.state.PathNames(final["repo_path"], workflow.repo_read_excludes(value, repo))
    ended, current = names.files(end_manifest["files"]), names.files(final["files"])
    workflow.require(all(key in ended and ended[key] == content for key, content in current.items()),
                     "Slice source changed after gate repair")
    operation_paths = workflow.agent_operation_seals(str(contract), value, end)
    workflow.require(bool(operation_paths), "Slice gate repair operation evidence is missing")
    raw = workflow.guarded_load(operations / (identifier + "-task.json"), value)
    workflow.require(isinstance(raw, dict) and isinstance(raw.get("locks"), list), "Invalid slice gate repair operation")
    for path in [Path("/tmp"), value["repo_paths"][repo], raw.get("cwd"), raw.get("role_snapshot_path"),
                 raw.get("phase_start_path"), *(entry.get("path") for entry in raw["locks"] if isinstance(entry, dict)),
                 *(operations / (identifier + suffix) for suffix in (".lock", "-dispatch.json", "-task.json", "-role.json",
                    "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr"))]:
        workflow.require(isinstance(path, (str, Path)) and Path(path).is_absolute(), "Invalid gate repair operation path")
        workflow.guard_path(path, value)
    workflow.require(all(isinstance(entry, dict) and isinstance(entry.get("path"), str) for entry in raw["locks"]),
                     "Invalid slice gate repair lock")
    task = agent.load_task(operations, identifier, check_live_role=False)
    declaration, _ = agent.operation_journal.read(operations / (identifier + "-dispatch.json"))
    agent.validate_dispatch(task, declaration, start)
    reservation = workflow.guarded_load(observation["ready_state"]["path"], value)["slice_gate_reservation"]
    workflow.require(task.get("role") == "implementer" and task.get("session_id") == previous["author_agent_id"]
                     and task.get("prompt", "").startswith(response.bound_prompt(value, repo, slice_id, previous_path,
                         previous, task_path, observation["schedule_sha256"], reservation)), "Slice gate repair task differs")
    if match:
        number = int(match.group(1))
        prior_id = base if number == 1 else base + "-retry-" + str(number - 1)
        prior_end = retry.boundary_path(contract, prior_id, value, workflow=workflow)
        marker = retry.common_retry.retry.reference_marker({"path": str(prior_end), "sha256": workflow.guarded_sha(prior_end, value)})
        workflow.require(task["prompt"].splitlines().count(marker) == 1, "Slice gate retry lacks its source attempt")
    if pending_adoptions:
        workflow.require(recovery is not None and report is not None, "Slice gate repair reconciliation is missing")
        reference = workflow.guarded_load(recovery, value)["reconciliation"]
        workflow.require(task["prompt"].splitlines().count(response.reconciliation_marker(reference, pending_adoptions)) == 1,
                         "Slice gate repair dispatch does not bind its reconciliation")
    observed = agent.inspect(operations, identifier, recorded_end=end)
    workflow.require(observed.get("status") in {"result", "recovered-result"}
                     and observed.get("agent", {}).get("status") == "completed"
                     and observed["agent"].get("session_id") == previous["author_agent_id"],
                     "Slice gate repair author result is unavailable")
    handoff = response.decode(observed["agent"]["result"])
    workflow.require(handoff.get("status") == "done", "Slice gate repair has no completed handoff")
    draft, matrix = response.handoff_paths(handoff, evidence)
    workflow.require(draft != capsule and (matrix is None or str(matrix) == request.get("matrix_path")),
                     "Slice gate repair handoff differs")
    for path in (draft, *([matrix] if matrix else [])):
        workflow.guard_path(path, value)
    workflow.require(workflow.guarded_load(checkpoint, value) == response.checkpoint(identifier, previous["author_agent_id"],
        draft, task_path, matrix, hash_file=lambda path: workflow.guarded_sha(path, value)), "Slice gate repair checkpoint differs")
    history = workflow.history(root / repo / "slices" / slice_id, value)
    workflow.require(history and history[0][2].get("implementation_task_path"), "Slice gate repair lacks original task")
    original_task_path = history[0][2]["implementation_task_path"]
    original_task = workflow.guarded_load(original_task_path, value)
    original_phase = history[0][2].get("implementation_phase_id")
    workflow.require(isinstance(original_phase, str) and re.fullmatch(r"[A-Za-z0-9_-]+", original_phase),
                     "Invalid original slice author phase")
    original_operation_path = operations / (original_phase + "-task.json")
    original_operation = agent.load_task(operations, original_phase, check_live_role=False)
    workflow.require(original_operation.get("role") == "implementer" and original_operation.get("host") == task.get("host")
                     and original_operation.get("role_sha256") == task.get("role_sha256"), "Slice gate repair author role differs")
    artifact_task = workflow.guarded_load(task_path, value)
    item = workflow.selected_slice(value, repo, slice_id, value["slice_schedules"][repo]["path"])
    expected_task = {**original_task, "slice_author_phase_id": identifier, "evidence_dir": str(evidence)}
    workflow.require(artifact_task == expected_task and artifact_task.get("write_scope") == item["write_scope"],
                     "Slice gate repair artifact task differs from the original")
    draft_data, capsule_data, intent_data = (workflow.guarded_load(path, value) for path in (draft, capsule, intent))
    manifest = workflow.state.checked_manifest(sidecar, loader=lambda path: workflow.guarded_load(path, value))
    capsule_rules.validate(draft_data, require=workflow.require)
    expected_intent = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
        "target": str(capsule), "written_by": previous["author_agent_id"], "source_fingerprint": manifest["fingerprint"], "draft": draft_data}
    expected_capsule = {**draft_data, "schema_version": 2, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
        "written_by": previous["author_agent_id"], "source_fingerprint": manifest["fingerprint"], "manifest_path": str(sidecar)}
    workflow.require(intent_data == expected_intent and capsule_data == expected_capsule, "Slice gate repair capsule differs")
    validate_capsule_source(manifest, final, request.get("touched", previous["touched"]), workflow=workflow, names=names,
                            integration=bool(previous.get("integration_path") or request.get("integration_path")),
                            read_excludes=workflow.repo_read_excludes(value, repo))
    adoption_paths = adoption.validate(contract, value, repo, task_path, evidence, final, workflow=workflow)
    adopted = {workflow.guarded_load(path, value)["path"] for path in adoption_paths if Path(path).parent.name == "adoptions"}
    workflow.require(names.keys(pending_adoptions) <= names.keys(adopted), "Slice gate repair has unadopted reconciled paths")
    return [str(start_path), str(end_path), str(task_path), str(original_task_path), str(original_operation_path),
            str(checkpoint), str(draft), str(capsule), str(sidecar), str(intent),
            *([str(matrix)] if matrix else []), *operation_paths, *source_paths, *retry_paths, *adoption_paths]
