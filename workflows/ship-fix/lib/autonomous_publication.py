"""Publish a bound autonomous candidate into its exclusively initialized run."""

import hashlib
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets


HERE = Path(__file__).resolve().parent
_state_spec = importlib.util.spec_from_file_location("ship_publication_state", HERE.parent / "scripts/ship_state.py")
state = importlib.util.module_from_spec(_state_spec)
_state_spec.loader.exec_module(state)
_scope_spec = importlib.util.spec_from_file_location("ship_publication_scope", HERE / "autonomy_scope.py")
scope_rules = importlib.util.module_from_spec(_scope_spec)
_scope_spec.loader.exec_module(scope_rules)


def encoded(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=True) + "\n").encode()


def publish_once(path, payload, policies):
    path = state.guard_excluded_paths(Path(path).absolute(), policies, pinned=True)
    temporary = state.guard_excluded_paths(path.parent / (".autonomy-bootstrap-" + secrets.token_hex(16)), policies, pinned=True)
    try:
        state.publish_once(path, lambda handle: handle.write(payload), pinned=True, temporary_path=temporary, sync=True, mode=0o600)
    except FileExistsError:
        if state.capture_bytes(path) != payload:
            raise ValueError("Existing bootstrap artifact differs: " + path.name)


def publish_candidate(project_root, run_dir, candidate):
    """Publish only into a run whose immutable metadata names this exact candidate."""
    run = Path(run_dir)
    if not run.is_absolute() or ".." in run.parts or not isinstance(candidate, dict) or not isinstance(candidate.get("contract"), dict):
        raise ValueError("Invalid autonomous publication input")
    policies = state.read_policy_input(candidate["contract"])
    guarded_run = state.guard_excluded_paths(run, policies, pinned=True)
    if guarded_run != run:
        raise ValueError("Autonomous run path must be canonical")
    with state.open_directory(run) as directory:
        fcntl.flock(directory, fcntl.LOCK_EX)
        try:
            return _publish_candidate(project_root, run_dir, candidate)
        finally:
            fcntl.flock(directory, fcntl.LOCK_UN)


def _publish_candidate(project_root, run_dir, candidate):
    project, run = Path(project_root), Path(run_dir)
    if not project.is_absolute() or not run.is_absolute() or ".." in project.parts or ".." in run.parts:
        raise ValueError("Bootstrap paths must be absolute")
    if not isinstance(candidate, dict) or not isinstance(candidate.get("contract"), dict):
        raise ValueError("Invalid autonomous candidate")
    contract = candidate["contract"]
    payload = encoded(contract)
    contract_hash = hashlib.sha256(payload).hexdigest()
    descriptors = candidate.get("scope_descriptors")
    binding = candidate.get("bootstrap_binding")
    if (candidate.get("contract_bytes") != payload or candidate.get("contract_sha256") != contract_hash
            or not isinstance(descriptors, dict) or not isinstance(binding, dict)
            or candidate.get("bootstrap_sha256") != state.digest(binding)):
        raise ValueError("Autonomous candidate changed after compilation")
    workflow = contract.get("workflow")
    if workflow not in {"ship", "fix"} or run.parent != project / "plans" / ("." + workflow + "-runs"):
        raise ValueError("Bootstrap run is outside the project workflow directory")
    repos = contract.get("repos")
    if (not isinstance(repos, list) or not repos or not all(isinstance(repo, str) for repo in repos)
            or len(set(repos)) != len(repos) or set(descriptors) != set(repos)
            or contract.get("run_id") != run.name):
        raise ValueError("Autonomous candidate repository binding mismatch")
    for repo in repos:
        state.relative_path(repo)
    plan_path = contract.get("plan_path") if workflow == "ship" else None
    expected_binding = {"schema_version": 1, "project_root": str(project), "run_dir": str(run), "workflow": workflow,
                        "description": candidate.get("description"), "plan_path": plan_path,
                        "source_sha256": candidate.get("source_sha256"), "contract_sha256": contract_hash,
                        "scope_descriptors": descriptors}
    if binding != expected_binding:
        raise ValueError("Autonomous bootstrap binding differs from the candidate")
    policies = state.read_policy_input(contract)
    metadata_path = state.guard_excluded_paths(run / "run.json", policies, pinned=True)
    metadata = json.loads(state.capture_bytes(metadata_path))
    if (not isinstance(metadata, dict) or metadata.get("schema_version") != 2 or metadata.get("run_id") != run.name
            or metadata.get("workflow") != workflow or metadata.get("repos") != repos
            or metadata.get("description") != candidate.get("description")
            or metadata.get("autonomy_bootstrap_sha256") != candidate["bootstrap_sha256"]
            or (workflow == "ship" and metadata.get("plan_path") != plan_path)):
        raise ValueError("Run metadata does not bind this autonomous candidate")
    recorded_authorization = metadata.get("autonomy_bootstrap_authorization")
    recorded_time = metadata.get("autonomy_bootstrap_approved_at")
    if recorded_authorization is not None or recorded_time is not None:
        if (recorded_authorization != contract.get("autonomy", {}).get("user_authorization")
                or recorded_time != contract.get("autonomy", {}).get("approved_at")):
            raise ValueError("Run metadata autonomy authorization differs from the candidate")
    for repo in repos:
        scope_rules.validate(descriptors[repo], contract, repo, contract_hash, state=state, require=state.require)
    files = {run / "inputs/autonomy-bootstrap.json": encoded(binding), run / "contract.json": payload}
    schedules = candidate.get("slicer_schedules", {})
    if not isinstance(schedules, dict) or set(schedules) != set(contract.get("slice_schedules", {})):
        raise ValueError("Autonomous slicer schedules differ from the contract")
    for repo, item in schedules.items():
        declared = contract["slice_schedules"][repo]
        expected = run / "inputs" / ("autonomous-slices-" + state.digest(repo) + ".json")
        if (not isinstance(item, dict) or set(item) != {"path", "sha256", "content"}
                or item.get("path") != str(expected) or not isinstance(item.get("content"), bytes)
                or hashlib.sha256(item["content"]).hexdigest() != item.get("sha256")
                or declared != {"path": str(expected), "sha256": item["sha256"]}):
            raise ValueError("Invalid autonomous slicer schedule artifact")
        files[expected] = item["content"]
    for repo in repos:
        files[run / "inputs" / ("autonomy-scope-" + state.digest(repo) + ".json")] = encoded(descriptors[repo])
    if workflow == "ship":
        if not isinstance(plan_path, str) or not Path(plan_path).is_absolute():
            raise ValueError("Invalid approved plan path")
        plan = state.guard_excluded_paths(Path(plan_path), policies, pinned=True)
        plan_bytes = state.capture_bytes(plan)
        if (hashlib.sha256(plan_bytes).hexdigest() != candidate.get("source_sha256")
                or contract.get("plan_sha256") != candidate.get("source_sha256")
                or contract.get("approved_snapshot") != str(run / "approved-plan.md")):
            raise ValueError("Approved plan changed before bootstrap publication")
        files[run / "approved-plan.md"] = plan_bytes
    elif hashlib.sha256(candidate["description"].encode("utf-8")).hexdigest() != candidate.get("source_sha256"):
        raise ValueError("Original fix request changed before bootstrap publication")
    for path in files:
        state.guard_excluded_paths(path, policies, pinned=True)
    activity = state.guard_excluded_paths(run / "activity-started.json", policies, pinned=True)
    started = state.guarded_exists(activity, policies)
    for repo in repos:
        directory = state.guard_excluded_paths(run / repo, policies, pinned=True)
        if state.guarded_exists(directory, policies):
            with state.open_directory(directory) as fd:
                started = started or any(re.fullmatch(r"state-[0-9]+\.json", name) for name in os.listdir(fd))
    for path, content in files.items():
        if state.guarded_exists(path, policies):
            if state.capture_bytes(path) != content:
                raise ValueError("Existing bootstrap artifact differs: " + path.name)
        elif started:
            raise ValueError("Cannot publish missing bootstrap artifacts after work started")
    spec = importlib.util.spec_from_file_location("ship_publication_workflow", HERE.parent / "scripts/ship_workflow.py")
    workflow_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(workflow_module)
    if started:
        workflow_module.contract(str(run / "contract.json"))
        return {"status": "prepared", "contract_path": str(run / "contract.json"),
                "bootstrap_sha256": candidate["bootstrap_sha256"], "contract_sha256": candidate["contract_sha256"]}
    # Snapshot precedes contract: a failed setup never freezes a missing approved plan.
    prefix = (([run / "approved-plan.md"] if workflow == "ship" else [])
              + [run / "inputs/autonomy-bootstrap.json"] + [Path(item["path"]) for item in schedules.values()])
    for path in prefix:
        publish_once(path, files[path], policies)
    workflow_module.contract(str(run / "contract.json"), draft=contract)
    ordered = [run / "contract.json"] + [run / "inputs" / ("autonomy-scope-" + state.digest(repo) + ".json") for repo in repos]
    for path in ordered:
        publish_once(path, files[path], policies)
    workflow_module.contract(str(run / "contract.json"))
    return {"status": "prepared", "contract_path": str(run / "contract.json"),
            "bootstrap_sha256": candidate["bootstrap_sha256"], "contract_sha256": candidate["contract_sha256"]}
