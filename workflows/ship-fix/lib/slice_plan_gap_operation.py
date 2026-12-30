"""Verify a real resumed-author operation for a sliced plan-gap repair."""

import importlib.util
from pathlib import Path
import re


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_plan_gap_operation_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verify(contract_path, value, repo, slice_id, checkpoint_path, checkpoint_sha, checkpoint, auth,
           start, end, task_path, *, workflow):
    """Verify operation identity and handoff; callers must separately audit source and evidence."""
    contract, root = Path(contract_path), Path(contract_path).parent
    identifier = start.get("phase_id") if isinstance(start, dict) else None
    failed_check = auth.get("kind") == "autonomous-slice-failed-check-v2"
    pattern = (r"auto-slice-failed-check-[0-9a-f]{64}(?:-retry-[1-9][0-9]*)?" if failed_check else
               r"auto-slice-plan-gap-[0-9a-f]{64}(?:-retry-[1-9][0-9]*)?")
    workflow.require(isinstance(identifier, str) and re.fullmatch(pattern, identifier), "Invalid slice integration phase")
    start_path = root / "telemetry" / (identifier + "-start.json")
    task_path = Path(task_path)
    workflow.require(task_path == root / "tasks" / (identifier + ".json"), "Invalid slice plan-gap task path")
    identity = {"run_id": value["run_id"], "workflow": value["workflow"], "repo": repo, "slice_id": slice_id,
                "phase_id": identifier, "phase": "review-fix", "action": "integration-fix",
                "previous_state_path": checkpoint["previous_state_path"],
                "previous_state_sha256": checkpoint["previous_state_sha256"],
                "integration_checkpoint_path": str(checkpoint_path), "integration_checkpoint_sha256": checkpoint_sha,
                "agent_id": checkpoint["author_agent_id"]}
    target = workflow.guarded_load(checkpoint["previous_state_path"], value)
    identity["round"] = target["latest_review_round"]
    observation = {"path": str(checkpoint_path), "sha256": checkpoint_sha,
                   "author_agent_id": checkpoint["author_agent_id"],
                   "previous_state_path": checkpoint["previous_state_path"],
                   "previous_state_sha256": checkpoint["previous_state_sha256"],
                   "start_manifest": checkpoint["start_manifest"], "start_manifest_sha256": checkpoint["start_manifest_sha256"],
                   "authorization_path": checkpoint["authorization_path"], "authorization_sha256": checkpoint["authorization_sha256"],
                   "reservation_path": checkpoint["reservation_path"], "reservation_sha256": checkpoint["reservation_sha256"]}
    workflow.require(isinstance(end, dict) and all(start.get(key) == item and end.get(key) == item
                     for key, item in identity.items()) and start.get("event") == "phase-start"
                     and end.get("event") == "phase-end" and end.get("status") == "passed"
                     and end.get("start_sha256") == workflow.guarded_sha(start_path, value)
                     and workflow.guarded_sha(checkpoint_path, value) == checkpoint_sha
                     and start.get("slice_integration_source") == end.get("slice_integration_source") == observation
                     and workflow.timestamp(checkpoint["at"]) <= workflow.timestamp(start["at"]) <= workflow.timestamp(end["at"]),
                     "Slice plan-gap phase differs from its original author")
    paths = workflow.agent_operation_seals(str(contract), value, end)
    workflow.require(bool(paths), "Slice plan-gap operation evidence is missing")
    agent = load("agent_operation")
    operation = agent.load_task(root / "operations", identifier, check_live_role=False)
    declaration = workflow.guarded_load(root / "operations" / (identifier + "-dispatch.json"), value)
    agent.validate_dispatch(operation, declaration, start)
    history = workflow.history(root / repo / "slices" / slice_id, value)
    workflow.require(history and isinstance(history[0][2].get("implementation_phase_id"), str),
                     "Slice plan-gap has no original author operation")
    original = agent.load_task(root / "operations", history[0][2]["implementation_phase_id"], check_live_role=False)
    if failed_check:
        attribution = workflow.guarded_load(auth["attribution_path"], value)
        prefix = load("slice_failed_check_dispatch").bound_prompt(value, repo, slice_id, task_path, checkpoint_path,
            checkpoint_sha, checkpoint, auth, attribution, workflow=workflow)
    else:
        assessment = workflow.guarded_load(auth["assessment_path"], value)
        prefix = load("slice_plan_gap_dispatch").bound_prompt(value, repo, slice_id, task_path, checkpoint_path,
            checkpoint_sha, checkpoint, auth, assessment, workflow=workflow)
    workflow.require(operation.get("role") == original.get("role") == "implementer"
                     and operation.get("host") == original.get("host")
                     and operation.get("role_sha256") == original.get("role_sha256")
                     and operation.get("session_id") == checkpoint["author_agent_id"]
                     and operation.get("prompt", "").startswith(prefix),
                     "Slice plan-gap task differs from the original author or assessment")
    observed = agent.inspect(root / "operations", identifier, recorded_end=end)
    workflow.require(observed.get("status") in {"result", "recovered-result"}
                     and observed.get("agent", {}).get("status") == "completed"
                     and observed["agent"].get("session_id") == checkpoint["author_agent_id"],
                     "Slice plan-gap author result is unavailable")
    handoff = load("agent_slice_gate_result").decode(observed["agent"]["result"])
    workflow.require(handoff.get("status") == "done", "Slice plan-gap author did not finish")
    return {"handoff": handoff, "operation_paths": paths, "task": operation, "phase_id": identifier}


def verify_scoped_sources(contract_path, value, repo, checkpoint, start, end, final, touched, write_scope, *, workflow,
                          expected_start=None):
    """Check scoped phase boundaries; full inventory and first-touch evidence are checked separately."""
    initial = workflow.manifest(value, repo, checkpoint["start_manifest"])
    workflow.require(workflow.guarded_sha(checkpoint["start_manifest"], value) == checkpoint["start_manifest_sha256"],
                     "Slice plan-gap starting manifest changed")
    begin = start.get("repair_source", {}).get("manifest")
    ended = end.get("repair_source", {}).get("manifest")
    workflow.require(isinstance(begin, dict) and isinstance(ended, dict) and isinstance(final, dict)
                     and isinstance(touched, list) and all(isinstance(item, str) for item in touched)
                     and isinstance(write_scope, list), "Invalid slice plan-gap source inputs")
    contract_sha = workflow.guarded_sha(contract_path, value)
    for boundary, source in ((start, begin), (end, ended)):
        workflow.require(set(source) == {"repo_path", "head", "files", "fingerprint"}
                         and isinstance(source.get("files"), dict) and source.get("repo_path") == initial["repo_path"]
                         and source.get("fingerprint") == workflow.state.digest(
                             {key: source[key] for key in ("repo_path", "head", "files")})
                         and boundary["repair_source"].get("contract_sha256") == contract_sha
                         and workflow.timestamp(boundary["at"]) <= workflow.timestamp(boundary["repair_source"]["observed_at"]),
                         "Invalid slice plan-gap phase source observation")
    names = workflow.source_names(value, repo)
    expected_start = initial if expected_start is None else expected_start
    workflow.require(isinstance(expected_start, dict) and set(expected_start) == {"repo_path", "head", "files", "fingerprint"}
                     and expected_start.get("repo_path") == initial["repo_path"]
                     and expected_start.get("head") == initial["head"] and isinstance(expected_start.get("files"), dict)
                     and expected_start.get("fingerprint") == workflow.state.digest(
                         {key: expected_start[key] for key in ("repo_path", "head", "files")}),
                     "Invalid slice plan-gap retry source")
    initial_files, begin_files, end_files, final_files = (names.files(item["files"]) for item in (expected_start, begin, ended, final))
    workflow.require(begin.get("head") == initial.get("head") == ended.get("head") == final.get("head")
                     and all(begin_files.get(key, workflow.state.MISSING) == item for key, item in initial_files.items())
                     and set(initial_files) | names.keys(touched) <= set(final_files)
                     and all(end_files.get(key, workflow.state.MISSING) == item for key, item in final_files.items()),
                     "Slice plan-gap source differs from its checkpoint or final state")
    changed = names.changed(begin, ended, missing=workflow.state.MISSING)
    workflow.require(changed <= names.keys(touched), "Slice plan-gap changed an unregistered path")
    spellings = names.spellings(set(begin["files"]) | set(ended["files"]))
    workflow.require(all(any(workflow.in_scope(path, write_scope, names) for path in spellings[key]) for key in changed),
                     "Slice plan-gap changed a path outside its approved scope")
    return sorted(changed)


def verify_full_sources(contract_path, value, repo, slice_id, identifier, checkpoint_sha, start, end, final,
                        touched, write_scope, *, workflow, end_inventory_field="slice_plan_gap_end_inventory"):
    """Reject every unregistered change observed across the whole permitted phase inventory."""
    contract = Path(contract_path)
    start_non_git = start.get("slice_integration_inventory")
    start_git = start.get("slice_git_integration_inventory")
    ending = end.get(end_inventory_field)
    workflow.require((start_non_git is None) != (start_git is None) and isinstance(ending, dict)
                     and set(ending) == {"kind", "observation"}, "Slice plan-gap full source observations are missing")
    scope = load("slice_repo_scope_reconciliation")
    if start_non_git is not None:
        workflow.require(ending["kind"] == "non-git", "Slice plan-gap inventory kind changed")
        before = scope.verify_observation(start_non_git, value, repo, slice_id, identifier,
            workflow.guarded_sha(contract, value), checkpoint_sha, workflow=workflow)
        after = scope.verify_observation(ending["observation"], value, repo, slice_id, identifier,
            workflow.guarded_sha(contract, value), checkpoint_sha, workflow=workflow)
    else:
        workflow.require(ending["kind"] == "git", "Slice plan-gap inventory kind changed")
        git = load("git_slice_inventory")
        before = git.verify_observation(start_git, value, repo, slice_id, identifier, contract, checkpoint_sha, workflow=workflow)
        after = git.verify_observation(ending["observation"], value, repo, slice_id, identifier, contract, checkpoint_sha,
                                       workflow=workflow)
    workflow.require(isinstance(touched, list) and ending["observation"].get("registered") == sorted(set(touched)),
                     "Slice plan-gap end inventory differs from its confirmed paths")
    names = workflow.source_names(value, repo)
    begin = start.get("repair_source", {}).get("manifest")
    ended = end.get("repair_source", {}).get("manifest")
    workflow.require(isinstance(begin, dict) and isinstance(ended, dict), "Slice plan-gap scoped observations are missing")
    scope.match_scoped(before, begin, names, workflow=workflow)
    scope.match_scoped(after, ended, names, workflow=workflow)
    scope.match_scoped(after, final, names, workflow=workflow)
    changed = names.changed(before, after, missing=workflow.state.MISSING)
    spellings = names.spellings(set(before["files"]) | set(after["files"]))
    workflow.require(changed <= names.keys(touched)
                     and all(any(workflow.in_scope(path, write_scope, names) for path in spellings[key]) for key in changed),
                     "Slice plan-gap full inventory contains unregistered or unauthorized changes")
    return {"before": before, "after": after, "changed": sorted(changed)}
