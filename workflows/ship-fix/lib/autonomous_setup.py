"""Initialize an explicitly scoped repository without assuming a chat session."""

import fcntl
from datetime import datetime, timezone
import hashlib
import importlib.util
import os
from pathlib import Path
import re
import secrets


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_setup_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


implementation = load("autonomous_implementation")
scope_rules = load("autonomy_scope")
non_git_inventory = load("non_git_inventory")
review, workflow, journal, runtime = implementation.review, implementation.workflow, implementation.journal, implementation.runtime


def descriptor_path(contract, repo):
    return Path(contract).parent / "inputs" / ("autonomy-scope-" + workflow.state.digest(repo) + ".json")


def checked_descriptor(contract, value, repo):
    path = descriptor_path(contract, repo)
    workflow.guard_path(path, value)
    if not review.phase.artifact_exists(path):
        return None
    descriptor, _ = journal.read(path)
    return scope_rules.validate(descriptor, value, repo, workflow.guarded_sha(contract, value),
                                state=workflow.state, require=workflow.require)


def checked_bootstrap(contract, value, repo, descriptor):
    metadata_path = contract.parent / "run.json"
    binding_path = contract.parent / "inputs/autonomy-bootstrap.json"
    for path in (metadata_path, binding_path):
        workflow.guard_path(path, value)
    metadata, _ = journal.read(metadata_path)
    if not isinstance(metadata, dict):
        raise ValueError("Invalid run metadata")
    if "autonomy_bootstrap_sha256" not in metadata:
        return None
    binding, _ = journal.read(binding_path)
    return scope_rules.validate_bootstrap(binding, metadata, value, contract, repo, descriptor,
                                          workflow.guarded_sha(contract, value), state=workflow.state, require=workflow.require)


def setup_is_valid(contract, value):
    root = contract.parent
    directory = root / "telemetry"
    for path in (directory, root / "setup-seals"):
        workflow.guard_path(path, value)
    if not workflow.guarded_exists(directory, value):
        return False
    for name in workflow.guarded_names(directory, value):
        match = re.fullmatch(r"(setup-[A-Za-z0-9_.-]+)-end\.json", name)
        if not match:
            continue
        phase_id = match.group(1)
        start_path, end_path = directory / (phase_id + "-start.json"), directory / name
        seal_path = root / "setup-seals" / (phase_id + ".json")
        for path in (start_path, end_path, seal_path):
            workflow.guard_path(path, value)
        if not review.phase.artifact_exists(start_path) or not review.phase.artifact_exists(seal_path):
            continue
        start, start_hash = journal.read(start_path)
        end, _ = journal.read(end_path)
        seal, _ = journal.read(seal_path)
        shared = {"schema_version": 2, "run_id": value["run_id"], "workflow": value["workflow"],
                  "repo": None, "phase_id": phase_id, "phase": "setup"}
        if (isinstance(start, dict) and isinstance(end, dict)
                and all(start.get(key) == item and end.get(key) == item for key, item in shared.items())
                and start.get("event") == "phase-start" and end.get("event") == "phase-end"
                and end.get("status") == "passed" and end.get("start_sha256") == start_hash
                and workflow.timestamp(start["at"]) <= workflow.timestamp(end["at"]) <= datetime.now(timezone.utc)
                and seal == {"schema_version": 2, "run_id": value["run_id"], "phase_id": phase_id,
                             "contract_sha256": workflow.guarded_sha(contract, value)}):
            return True
    return False


def advance(project_root, contract_path, repo, host, executable, *, verify_models=True,
            inherited_policy=(), expected_contract_sha256=None):
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Autonomous setup requires absolute project and contract paths")
    if inherited_policy and expected_contract_sha256 is None:
        guarded = workflow.state.guard_excluded_paths(contract, inherited_policy, pinned=True)
        with workflow.state.capture_open(guarded) as handle:
            expected_contract_sha256 = hashlib.sha256(handle.read()).hexdigest()
    value = workflow.contract(str(contract), inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    if (repo not in value["repos"] or value.get("autonomy") is None or value.get("from_review")
            or value.get("slice_schedules", {}).get(repo)
               and value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is not True):
        raise ValueError("Autonomous setup requires an authorized repository with bound slice authors")
    policy = value.get("telemetry_policy", {})
    required = ("repair_phase_required", "agent_review_required", "agent_implementation_required",
                "agent_repair_required", "agent_gate_repair_required", "agent_checker_required", "agent_plan_gap_required")
    if not all(policy.get(flag) is True for flag in required):
        raise ValueError("Autonomous setup requires the complete operation-bound lifecycle policy")
    descriptor = checked_descriptor(contract, value, repo)
    if descriptor is None:
        return {"status": "blocked", "reason": "Autonomous scope descriptor is missing",
                "descriptor_path": str(descriptor_path(contract, repo))}
    bootstrap = checked_bootstrap(contract, value, repo, descriptor)
    operations = contract.parent / "operations"
    runtime.guard(contract, [project, project / review.HELPER, Path(executable), operations, operations / "setup-step.lock"],
                  inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    with workflow.state.open_directory(operations, create=True) as directory:
        fd = journal.descriptor_paths.open_shared_file("setup-step.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                                                       0o600, dir_fd=directory)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return _advance(project, contract, value, repo, host, executable, descriptor, bootstrap, verify_models,
                            inherited_policy=inherited_policy, expected_contract_sha256=expected_contract_sha256)
        finally:
            os.close(fd)


def _advance(project, contract, value, repo, host, executable, descriptor, bootstrap, verify_models, *,
             inherited_policy=(), expected_contract_sha256=None):
    selected_journal = (runtime.BoundJournal(journal, contract, inherited_policy, expected_contract_sha256)
                        if inherited_policy or expected_contract_sha256 is not None else journal)
    def guard(paths):
        runtime.guard(contract, paths, inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    def deadline():
        return journal.autonomous_deadline(str(contract), inherited_policy=inherited_policy,
                                           expected_contract_sha256=expected_contract_sha256)
    def publish(path, item):
        return implementation.publish_once(contract, path, item, inherited_policy=inherited_policy,
                                           expected_contract_sha256=expected_contract_sha256)
    access_binding = ({"contract_path": str(contract), "contract_sha256": expected_contract_sha256,
                       "inherited_policy": inherited_policy} if expected_contract_sha256 is not None else None)
    events = workflow.history(contract.parent / repo, value)
    if events:
        path, latest = events[-1][1:]
        if (len(events) != 1 or latest.get("status") != "initialized"
                or latest.get("autonomy_scope_descriptor_path") != str(descriptor_path(contract, repo))):
            raise ValueError("Autonomous setup cannot replace an existing lifecycle")
        workflow.validate_history(str(contract), repo, inherited_policy=inherited_policy,
                                  expected_sha256=expected_contract_sha256)
        workflow.fresh(value, repo, latest["source_manifest"],
                       sorted(set(latest.get("scope", [])) | set(latest.get("source_scope", []))), latest.get("excludes", []))
        return {"status": "initialized", "state_path": str(path), "descriptor_path": str(descriptor_path(contract, repo))}
    if verify_models:
        review.ensure_models(project, contract, host, inherited_policy=inherited_policy,
                             expected_contract_sha256=expected_contract_sha256)
    if not setup_is_valid(contract, value):
        review.helper(project, "validate-run", "--contract", contract, "--attempt-id", "auto-" + secrets.token_hex(16),
                      access_binding=access_binding)
        if not setup_is_valid(contract, value):
            raise ValueError("Setup validation did not publish a matching passed seal")
    if checked_descriptor(contract, value, repo) != descriptor:
        raise ValueError("Autonomous scope descriptor changed")
    digest = workflow.state.digest(repo)
    directory = contract.parent / repo
    inputs = contract.parent / "inputs"
    scope = inputs / ("auto-scope-" + digest + ".json")
    source_scope = inputs / ("auto-source-scope-" + digest + ".json")
    baseline = directory / "baselines"
    manifest = directory / "auto-initial-source.json"
    request_path = inputs / ("auto-initialize-" + digest + ".json")
    output = directory / "state-1.json"
    runtime.guard(contract, [directory, inputs, scope, source_scope, baseline, manifest, request_path, output,
                             Path(value["repo_paths"][repo])], inherited_policy=inherited_policy,
                  expected_sha256=expected_contract_sha256)
    for path in (directory, inputs, baseline):
        with workflow.state.open_directory(path, create=True):
            pass
    locks = journal.repository_locks.paths([value["repo_paths"][repo]], write=True)
    descriptors = journal.acquire_repository_locks(locks)
    try:
        if workflow.history(directory, value):
            raise ValueError("Autonomous setup lifecycle changed before initialization")
        if checked_descriptor(contract, value, repo) != descriptor:
            raise ValueError("Autonomous scope descriptor changed before initialization")
        if checked_bootstrap(contract, value, repo, descriptor) != bootstrap:
            raise ValueError("Autonomous bootstrap binding changed before initialization")
        inventory = None
        git_inventory = None
        git_baselines = None
        extension = None
        effective_source_scope = descriptor["source_scope"]
        effective_excludes = descriptor["excludes"]
        if value.get("telemetry_policy", {}).get("non_git_inventory_required"):
            policies = workflow.read_policy(value)
            git_marker = workflow.state.guard_excluded_paths(Path(value["repo_paths"][repo]) / ".git", policies, pinned=bool(policies))
            if not workflow.state.guarded_exists(git_marker, policies):
                until = deadline()
                inventory = non_git_inventory.prepare_or_reuse(value["repo_paths"][repo], contract.parent, value, repo,
                                                               workflow=workflow, journal=selected_journal, deadline=until)
                baseline = Path(inventory["baseline_dir"])
                suffix = Path(inventory["inventory_path"]).parent.name
                manifest = directory / ("auto-initial-source-" + suffix + ".json")
                request_path = inputs / ("auto-initialize-" + digest + "-" + suffix + ".json")
                guard([baseline, manifest, request_path, Path(inventory["inventory_path"])])
            elif not value.get("slice_schedules", {}).get(repo):
                module = load("git_worktree_inventory")
                until = deadline()
                git_inventory = module.prepare_or_reuse(value["repo_paths"][repo], contract.parent, value, repo,
                                                        workflow=workflow, journal=selected_journal, deadline=until)
                effective_excludes = sorted(set(descriptor["excludes"]) | set(git_inventory["reserved_excludes"]))
                baseline = Path(git_inventory["baseline_dir"])
                suffix = Path(git_inventory["inventory_path"]).parent.name
                manifest = directory / ("auto-initial-source-" + suffix + ".json")
                request_path = inputs / ("auto-initialize-" + digest + "-" + suffix + ".json")
                guard([baseline, manifest, request_path, Path(git_inventory["inventory_path"])])
        if (value.get("slice_schedules", {}).get(repo)
                and value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True
                and workflow.guarded_exists(Path(value["repo_paths"][repo]) / ".git", value)):
            extension_path = inputs / ("slice-source-scope-" + digest + ".json")
            guard([extension_path])
            current = workflow.slice_source_scope_record(contract, value, repo, descriptor)
            if review.phase.artifact_exists(extension_path):
                saved, _ = journal.read(extension_path)
                workflow.require(saved == current, "Slice source changed after its initial snapshot")
            else:
                publish(extension_path, current)
            extension = extension_path
            effective_source_scope = sorted(set(descriptor["source_scope"]) | set(current["additions"]))
            module = load("git_slice_baselines")
            git_baselines = module.prepare_or_reuse(contract, value, repo, descriptor, extension,
                workflow.guarded_sha(extension, value), workflow=workflow, journal=selected_journal,
                deadline=deadline())
            baseline = Path(git_baselines["baseline_dir"])
            suffix = Path(git_baselines["path"]).parent.name
            manifest = directory / ("auto-initial-source-" + suffix + ".json")
            request_path = inputs / ("auto-initialize-" + digest + "-" + suffix + ".json")
            guard([baseline, manifest, request_path, Path(git_baselines["path"])])
        publish(scope, descriptor["scope"])
        publish(source_scope, effective_source_scope)
        if not review.phase.artifact_exists(manifest):
            capture = workflow.state.capture(value["repo_paths"][repo],
                sorted(set(descriptor["scope"]) | set(effective_source_scope)), effective_excludes,
                workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
            publish(manifest, capture)
        workflow.fresh(value, repo, str(manifest), sorted(set(descriptor["scope"]) | set(effective_source_scope)),
                       effective_excludes)
        request = {"status": "initialized", "source_manifest": str(manifest), "scope_path": str(scope),
                   "source_scope_path": str(source_scope), "baseline_dir": str(baseline), "excludes": effective_excludes,
                   "autonomy_scope_descriptor_path": str(descriptor_path(contract, repo)),
                   "autonomy_scope_descriptor_sha256": workflow.guarded_sha(descriptor_path(contract, repo), value)}
        if extension is not None:
            request.update(slice_source_scope_path=str(extension),
                           slice_source_scope_sha256=workflow.guarded_sha(extension, value))
        if git_baselines is not None:
            module.validate(contract, value, repo, descriptor, extension, workflow.guarded_sha(extension, value),
                            git_baselines["path"], git_baselines["sha256"], workflow=workflow, current=True,
                            deadline=deadline())
            request.update(git_slice_baselines_path=git_baselines["path"],
                           git_slice_baselines_sha256=git_baselines["sha256"])
        if inventory is not None:
            non_git_inventory.validate_candidate(inventory["inventory_path"], contract.parent, value, repo,
                                                  workflow=workflow, journal=selected_journal, current=True)
            request.update(non_git_inventory_path=inventory["inventory_path"],
                           non_git_inventory_sha256=inventory["inventory_sha256"])
        if git_inventory is not None:
            module.validate_candidate(git_inventory["inventory_path"], contract.parent, value, repo, workflow=workflow,
                                      journal=selected_journal, current=True, deadline=deadline())
            request.update(git_worktree_inventory_path=git_inventory["inventory_path"],
                           git_worktree_inventory_sha256=git_inventory["inventory_sha256"])
        if bootstrap is not None:
            request.update(autonomy_bootstrap_path=str(contract.parent / "inputs/autonomy-bootstrap.json"),
                           autonomy_bootstrap_sha256=workflow.state.digest(bootstrap))
        publish(request_path, request)
        review.helper(project, "transition", "--contract", contract, "--repo", repo, "--file", request_path, "--out", output,
                      access_binding=access_binding)
    finally:
        for descriptor_fd in reversed(descriptors):
            os.close(descriptor_fd)
    return {"status": "initialized", "state_path": str(output), "descriptor_path": str(descriptor_path(contract, repo))}
