"""Find an exactly matching autonomous run before creating a duplicate."""

import copy
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HERE = Path(__file__).resolve().parent
workflow = load("ship_existing_workflow", HERE.parent / "scripts/ship_workflow.py")
scope_rules = load("ship_existing_scope", HERE / "autonomy_scope.py")
state = workflow.state


def semantic_contract(value):
    """Ignore run identity and carried budgets when comparing an already authorized run."""
    ignored = {"run_id", "approved_snapshot", "autonomy", "autonomy_deadline_at", "initialize_all_repos",
               "budget_continuity", "successor_scopes"}
    result = {key: copy.deepcopy(item) for key, item in value.items() if key not in ignored and not key.startswith("_")}
    policy = result.get("telemetry_policy")
    if result.get("autonomous_slicer_bindings") is not None:
        result.pop("autonomous_slicer_bindings", None)
        result.pop("slice_schedules", None)
        if isinstance(policy, dict):
            policy.pop("agent_slice_implementation_required", None)
    if isinstance(policy, dict) and not any(item.get("assessment_repo") for item in result.get("criteria", [])
                                            if isinstance(item, dict)):
        policy.pop("cross_repo_checker_binding_required", None)
    if isinstance(policy, dict) and not result.get("repo_handoffs"):
        policy.pop("local_input_binding_required", None)
        policy.pop("agent_deliverable_binding_required", None)
        policy.pop("agent_handoff_binding_required", None)
    return result


def find(project_root, target_run, candidate, *, include_target=False):
    project, target = Path(project_root), Path(target_run)
    value = candidate["contract"]
    policies = state.read_policy_input(value)
    related = []
    ambiguous_legacy = []

    def matching_legacy_metadata(root, effective_policies=policies):
        path = state.guard_excluded_paths(root / "run.json", effective_policies, pinned=bool(effective_policies))
        if not state.guarded_exists(path, effective_policies):
            return False
        metadata = json.loads(state.capture_bytes(path))
        return (isinstance(metadata, dict) and metadata.get("description") == candidate["description"]
                and metadata.get("workflow") in {"ship", "fix"} and isinstance(metadata.get("repos"), list)
                and bool(set(metadata["repos"]) & set(value["repos"]))
                and (metadata.get("workflow") != "ship" or value["workflow"] != "ship"
                     or metadata.get("plan_path") == value.get("plan_path")))

    target_path = state.guard_excluded_paths(target, policies, pinned=bool(policies))
    for group in (project / "plans/.ship-runs", project / "plans/.fix-runs"):
        directory = state.guard_excluded_paths(group, policies, pinned=bool(policies))
        if not state.guarded_exists(directory, policies):
            continue
        with state.open_directory(directory) as fd:
            names = sorted(os.listdir(fd))
        for name in names:
            state.relative_path(name)
            root = state.guard_excluded_paths(directory / name, policies, pinned=bool(policies))
            if root == target_path and not include_target:
                continue
            try:
                with state.open_directory(root):
                    pass
            except (FileNotFoundError, NotADirectoryError):
                continue
            path = state.guard_excluded_paths(root / "contract.json", policies, pinned=bool(policies))
            if not state.guarded_exists(path, policies):
                if matching_legacy_metadata(root):
                    ambiguous_legacy.append(root)
                continue
            other = json.loads(state.capture_bytes(path))
            if not isinstance(other, dict) or not isinstance(other.get("budget_work_items", {}), dict):
                raise ValueError("Invalid related run contract: " + str(path))
            combined_policies = (*policies, *state.read_policy_input(other))
            path = state.guard_excluded_paths(path, combined_policies, pinned=bool(combined_policies))
            other_work = dict(other.get("budget_work_items", {}))
            continuity = other.get("budget_continuity", [])
            if isinstance(continuity, list):
                for entry in continuity:
                    if isinstance(entry, dict) and entry.get("slice_id") is None and entry.get("repo") and entry.get("work_item"):
                        other_work.setdefault(entry["repo"], entry["work_item"])
            if not other_work and matching_legacy_metadata(root, combined_policies):
                ambiguous_legacy.append(root)
                continue
            other_roots = other.get("repo_paths")
            if not isinstance(other_roots, dict):
                if other_work:
                    raise ValueError("Invalid related run repository mapping: " + str(path))
                continue
            matches = []
            for repo, item in value["budget_work_items"].items():
                for other_repo, other_item in other_work.items():
                    other_path = other_roots.get(other_repo)
                    if item != other_item or not isinstance(other_path, str) or not Path(other_path).is_absolute():
                        continue
                    left = state.guard_excluded_paths(Path(value["repo_paths"][repo]), combined_policies, pinned=bool(combined_policies))
                    right = state.guard_excluded_paths(Path(other_path), combined_policies, pinned=bool(combined_policies))
                    if (left.resolve() if not combined_policies else left) == (right.resolve() if not combined_policies else right):
                        matches.append(repo)
            if matches:
                related.append((path, other, combined_policies))
    if ambiguous_legacy:
        raise ValueError("Potential legacy run requires continuity inspection before starting: " + str(ambiguous_legacy[0]))
    if not related:
        return None
    if len(related) != 1:
        raise ValueError("Multiple related runs require continuity reconciliation before starting a new run")
    contract_path, raw, combined_policies = related[0]
    return validate_existing(contract_path, raw, value, candidate, combined_policies)


def validate_existing(contract_path, raw, value, candidate, policies):
    with state.open_directory(contract_path.parent) as directory:
        fcntl.flock(directory, fcntl.LOCK_SH)
        try:
            contract_bytes = state.capture_bytes(contract_path)
            if json.loads(contract_bytes) != raw:
                raise ValueError("Related contract changed during discovery")
            metadata_path = state.guard_excluded_paths(contract_path.parent / "run.json", policies, pinned=bool(policies))
            metadata = json.loads(state.capture_bytes(metadata_path))
            if (not isinstance(metadata, dict) or metadata.get("description") != candidate["description"]
                    or metadata.get("workflow") != value["workflow"] or metadata.get("repos") != value["repos"]
                    or not isinstance(raw.get("autonomy"), dict) or raw["autonomy"].get("approved_by") != "user"
                    or semantic_contract(raw) != semantic_contract(value)):
                raise ValueError("Related run differs from the requested scope; continuity must be resolved first: " + str(contract_path))
            descriptors = {}
            for repo in value["repos"]:
                descriptor_path = contract_path.parent / "inputs" / ("autonomy-scope-" + state.digest(repo) + ".json")
                descriptor_path = state.guard_excluded_paths(descriptor_path, policies, pinned=bool(policies))
                if not state.guarded_exists(descriptor_path, policies):
                    raise ValueError("Related run lacks a comparable autonomous scope: " + str(contract_path))
                descriptor = json.loads(state.capture_bytes(descriptor_path))
                expected = candidate["scope_descriptors"][repo]
                if (not isinstance(descriptor, dict) or any(not isinstance(descriptor.get(key), list)
                        or any(not isinstance(item, str) for item in descriptor[key])
                        or sorted(descriptor[key]) != sorted(expected[key]) for key in ("scope", "source_scope", "excludes"))):
                    raise ValueError("Related run has a different autonomous scope: " + str(contract_path))
                descriptors[repo] = (descriptor_path, descriptor)
            checked = workflow.contract(str(contract_path), inherited_policy=policies)
            marker = metadata.get("autonomy_bootstrap_sha256")
            if marker is not None:
                binding_path = state.guard_excluded_paths(contract_path.parent / "inputs/autonomy-bootstrap.json", policies, pinned=bool(policies))
                binding = json.loads(state.capture_bytes(binding_path))
                for repo, (_, descriptor) in descriptors.items():
                    scope_rules.validate_bootstrap(binding, metadata, checked, contract_path, repo, descriptor,
                                                   workflow.guarded_sha(contract_path, checked), state=state, require=state.require)
            for repo in checked["repos"]:
                events = workflow.history(contract_path.parent / repo, checked)
                if events:
                    workflow.validate_history(str(contract_path), repo, inherited_policy=policies)
                if marker is None and (not events or events[0][2].get("autonomy_scope_descriptor_path") != str(descriptors[repo][0])):
                    raise ValueError("Related run lacks a sealed comparable scope: " + str(contract_path))
            contract_sha = hashlib.sha256(contract_bytes).hexdigest()
            workflow.require(workflow.guarded_sha(contract_path, checked) == contract_sha,
                             "Related contract changed during validation")
            return {"status": "existing-run", "contract_path": str(contract_path),
                    "contract_sha256": contract_sha,
                    "reason": "Matching autonomous work already has a run; continue its existing history and budget"}
        finally:
            fcntl.flock(directory, fcntl.LOCK_UN)
