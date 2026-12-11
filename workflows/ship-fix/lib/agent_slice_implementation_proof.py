"""Audit the observed author operation for an initial slice implementation."""

import importlib.util
from pathlib import Path
import re


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_author_proof_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agent = load("agent_operation")
response = load("agent_implementation_result")
binding = load("slice_author_binding")
retry = load("slice_author_retry")
capsule_rules = load("capsule_rules")
adoption = load("slice_adoption_proof")


def validate(contract_path, value, repo, slice_id, request, base, final, *, workflow, slice_cache=None, historical=False):
    """Return all immutable evidence proving the observed slice author and handoff."""
    contract = Path(contract_path)
    identifier = request.get("implementation_phase_id")
    workflow.require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier),
                     "Invalid slice implementation phase")
    root = contract.parent
    operations = root / "operations"
    start_path = root / "telemetry" / (identifier + "-start.json")
    end_path = root / "telemetry" / (identifier + "-end.json")
    task_path = root / "tasks" / (identifier + ".json")
    evidence = root / repo / "slices" / slice_id / "author" / identifier / "evidence"
    checkpoint = evidence.parent / "checkpoint.json"
    capsule = evidence / "capsules" / (identifier + ".json")
    sidecar = capsule.with_name(identifier + ".manifest.json")
    intent = capsule.with_name(identifier + ".intent.json")
    for path in (operations, start_path, end_path, task_path, evidence, checkpoint, capsule, sidecar, intent):
        workflow.guard_path(path, value)
    workflow.require(request.get("implementation_task_path") == str(task_path)
                     and request.get("implementation_capsule_path") == str(capsule),
                     "Slice implementation task or capsule differs from the phase")
    start = workflow.guarded_load(start_path, value)
    end = workflow.guarded_load(end_path, value)
    identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo,
                "slice_id": slice_id, "phase_id": identifier, "phase": "implement"}
    workflow.require(isinstance(start, dict) and isinstance(end, dict)
                     and all(start.get(key) == item and end.get(key) == item for key, item in identity.items())
                     and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                     and end.get("status") == "passed" and end.get("start_sha256") == workflow.guarded_sha(start_path, value)
                     and end.get("agent_id") == request.get("author_agent_id")
                     and isinstance(end.get("agent_id"), str) and end["agent_id"]
                     and end.get("checkpoint_path") == str(checkpoint)
                     and end.get("checkpoint_sha256") == workflow.guarded_sha(checkpoint, value),
                     "Slice implementation phase or author binding mismatch")
    workflow.require(workflow.timestamp(start["at"]) <= workflow.timestamp(end["at"]) <= workflow.timestamp(request["at"]),
                     "Slice implementation phase is outside its transition")
    observation = start.get("slice_author_source")
    workflow.require(isinstance(observation, dict) and observation == end.get("slice_author_source")
                     and start.get("slice_author_retry") == end.get("slice_author_retry"),
                     "Slice implementation source boundaries differ")
    repo_events = workflow.history(root / repo, value)
    git_source = start.get("slice_author_git_source")
    workflow.require(git_source == end.get("slice_author_git_source"), "Git slice author boundaries differ")
    if git_source is not None:
        workflow.require(repo_events and repo_events[0][2].get("git_slice_baselines_path") is not None,
                         "Unexpected Git slice author observation")
        git_author = load("git_initial_slice_author")
        full = git_author.verify(git_source, contract, value, repo, slice_id, identifier, workflow=workflow)
        git_author.inventory.scope.match_scoped(full, observation["manifest"], workflow.source_names(value, repo),
                                                workflow=workflow)
    touched = request.get("touched")
    workflow.require(isinstance(touched, list), "Slice implementation touched scope is missing")
    base_id = retry.base_identifier(value, repo, slice_id, observation["ready_state"], observation["schedule_sha256"],
                                    state=workflow.state)
    match = re.fullmatch(re.escape(base_id) + r"-retry-([1-9][0-9]*)", identifier)
    allowed = ()
    chain_paths = []
    initial_observation = observation
    if match:
        initial_observation, prior, reference, chain_paths = retry.validate_chain(contract, value, repo, slice_id,
            base_id, int(match.group(1)), start["at"], workflow=workflow, final_touched=touched, slice_cache=slice_cache)
        workflow.require(start.get("slice_author_retry") == reference and observation == prior["observation"],
                         "Slice implementation retry source differs")
        allowed = retry.allowed_paths(prior)
    else:
        workflow.require(start.get("slice_author_retry") is None, "Unexpected slice implementation retry")
    source_paths = binding.verify_historical(contract, value, repo, slice_id, observation, start["at"],
                                             workflow=workflow, slice_cache=slice_cache, allowed_touched=allowed)
    workflow.require(start.get("previous_state_path") == observation["ready_state"]["path"]
                     and start.get("previous_state_sha256") == observation["ready_state"]["sha256"],
                     "Slice author does not bind its ready state")
    metadata = root / "run.json"
    workflow.guard_path(metadata, value)
    metadata_record = workflow.guarded_load(metadata, value)
    metadata_hash = workflow.guarded_sha(metadata, value)
    started = response.validate_run_metadata(metadata_record, value, require=workflow.require, timestamp=workflow.timestamp)
    ready = workflow.guarded_load(observation["ready_state"]["path"], value)
    workflow.require(started <= workflow.timestamp(ready["at"]), "Slice ready state predates the run")
    workflow.require(base == binding.project_base(initial_observation, touched, workflow=workflow),
                     "Slice base does not match the observed starting source")
    operation_paths = workflow.agent_operation_seals(str(contract), value, end)
    workflow.require(bool(operation_paths), "Slice implementation lacks operation evidence")
    task = agent.load_task(operations, identifier, check_live_role=False)
    declaration, _ = agent.operation_journal.read(operations / (identifier + "-dispatch.json"))
    agent.validate_dispatch(task, declaration, start)
    workflow.require(task.get("role") == "implementer" and task.get("session_id") is None
                     and task.get("prompt", "").startswith(binding.prompt_prefix(value, repo, slice_id,
                         observation["ready_state"], task_path, observation["schedule_sha256"], metadata_hash)),
                     "Slice author task does not bind its starting source")
    observed = agent.inspect(operations, identifier, recorded_end=end)
    workflow.require(observed.get("status") in {"result", "recovered-result"}, "Slice author response is unavailable")
    author = observed["agent"]
    workflow.require(author.get("status") == "completed" and author.get("session_id") == end["agent_id"],
                     "Slice author response identity differs")
    handoff = response.decode(author["result"])
    workflow.require(handoff.get("status") == "done" and handoff.get("matrix") == request.get("matrix_path")
                     and response.valid_handoff_paths(handoff, evidence), "Slice author handoff differs")
    matrix, draft = Path(handoff["matrix"]), Path(handoff["capsule"])
    workflow.require(draft != capsule, "Slice author draft cannot be its final capsule")
    for path in (matrix, draft):
        workflow.guard_path(path, value)
    artifact_task = workflow.guarded_load(task_path, value)
    schedule = value["slice_schedules"][repo]["path"]
    item = workflow.selected_slice(value, repo, slice_id, schedule)
    expected_task = {"contract": str(contract), "repo": repo, "repo_path": value["repo_paths"][repo],
        "baseline_dir": str(workflow.guarded_resolve(Path(ready["baseline_dir"]).absolute(), value)),
        "touched": str(root / "tasks" / (base_id + "-touched.json")), "write_scope": item["write_scope"],
        "evidence_dir": str(evidence), "slice_id": slice_id, "slice_author_phase_id": identifier}
    workflow.require(artifact_task == expected_task, "Slice author artifact task differs from the ready state")
    current_scope = workflow.scope_input(artifact_task["touched"], value)
    workflow.require((set(touched) <= set(current_scope) if historical else current_scope == sorted(touched)),
                     "Slice author touched scope differs from its handoff")
    if historical and set(current_scope) != set(touched):
        root = workflow.guarded_resolve(Path(value["repo_paths"][repo]).absolute(), value)
        scope_path = workflow.guarded_resolve(Path(artifact_task["touched"]).absolute(), value)
        baseline = workflow.guarded_resolve(Path(artifact_task["baseline_dir"]).absolute(), value)
        journal = workflow.state.touched_scope.read(workflow.state, scope_path, repo, root, baseline, workflow.read_policy(value))
        names = workflow.state.PathNames(root, workflow.repo_read_excludes(value, repo))
        workflow.require(journal is not None and names.keys(current_scope) == names.keys(journal["initial"] | journal["confirmed"]),
                         "Expanded slice author scope lacks confirmed ownership")
    checkpoint_data = workflow.guarded_load(checkpoint, value)
    workflow.require(checkpoint_data == response.checkpoint(identifier, end["agent_id"], matrix, draft, task_path,
                     hash_file=lambda path: workflow.guarded_sha(path, value)), "Slice author checkpoint differs")
    draft_data = workflow.guarded_load(draft, value)
    capsule_data = workflow.guarded_load(capsule, value)
    intent_data = workflow.guarded_load(intent, value)
    manifest = workflow.state.checked_manifest(sidecar, loader=lambda path: workflow.guarded_load(path, value))
    capsule_rules.validate(draft_data, require=workflow.require)
    expected_intent = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
        "target": str(capsule), "written_by": end["agent_id"], "source_fingerprint": manifest["fingerprint"], "draft": draft_data}
    expected_capsule = {**draft_data, "schema_version": 2, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
        "written_by": end["agent_id"], "source_fingerprint": manifest["fingerprint"], "manifest_path": str(sidecar)}
    workflow.require(intent_data == expected_intent and capsule_data == expected_capsule,
                     "Slice capsule differs from the observed author and draft")
    workflow.state.match_source(manifest, final, workflow.repo_read_excludes(value, repo))
    adoption_paths = adoption.validate(contract, value, repo, task_path, evidence, final, workflow=workflow)
    return [str(start_path), str(end_path), str(task_path), str(checkpoint), str(draft), str(capsule),
            str(sidecar), str(intent), str(metadata), *operation_paths, *source_paths, *chain_paths, *adoption_paths]
