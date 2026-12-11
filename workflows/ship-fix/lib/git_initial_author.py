"""Bind an unsliced Git author to a preserved initial worktree and phase source."""

import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("ship_git_initial_author_inventory", Path(__file__).with_name("git_worktree_inventory.py"))
inventory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inventory)


def load(name):
    spec = importlib.util.spec_from_file_location("ship_git_initial_author_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def genesis(contract_path, value, repo, *, workflow):
    contract = Path(contract_path)
    events = workflow.history(contract.parent / repo, value)
    workflow.require(events and events[0][2].get("status") == "initialized", "Missing Git initialization")
    initial = events[0][2]
    workflow.bound(value, repo, initial)
    workflow.audit_autonomy_scope(str(contract), value, repo, events, 0)
    path, digest = initial.get("git_worktree_inventory_path"), initial.get("git_worktree_inventory_sha256")
    workflow.require(isinstance(path, str) and isinstance(digest, str)
                     and initial.get("artifact_hashes", {}).get(path) == digest
                     and workflow.guarded_sha(path, value) == digest, "Git worktree inventory was not sealed")
    checked = workflow.validate_git_worktree_inventory(path, {**value, "_contract_path": str(contract)}, repo, verify_contents=False)
    workflow.require(checked["inventory_sha256"] == digest and checked["baseline_dir"] == initial["baseline_dir"],
                     "Git worktree inventory differs from initialized state")
    source = workflow.manifest(value, repo, initial["initial_manifest"])
    inventory.require_scoped_projection(checked["source"], source, state=workflow.state,
                                         read_excludes=workflow.repo_read_excludes(value, repo))
    return {"path": path, "sha256": digest, "source": checked["source"], "baseline_dir": checked["baseline_dir"]}


def observation(contract, value, repo, phase_id, source, *, workflow, protected_paths=(), protection=None):
    initial = genesis(contract, value, repo, workflow=workflow)
    inventory.validate_manifest(source, state=workflow.state)
    workflow.require(source["repo_path"] == initial["source"]["repo_path"] and source["head"] == initial["source"]["head"],
                     "Git author source identity changed")
    result = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "phase_id": phase_id,
              "contract_sha256": workflow.guarded_sha(contract, value),
              "inventory": {"path": initial["path"], "sha256": initial["sha256"]}, "source": source}
    if protected_paths:
        workflow.require(isinstance(protection, dict), "Protected Git work lacks a saved baseline")
        result.update(protected_paths=sorted(protected_paths), protection=protection)
    else:
        workflow.require(protection is None, "Unexpected protected Git baseline")
    return result


def verify(record, contract, value, repo, phase_id, *, workflow, deadline=None):
    workflow.require(isinstance(record, dict), "Missing Git author source")
    expected = observation(contract, value, repo, phase_id, record.get("source"), workflow=workflow,
                           protected_paths=record.get("protected_paths", ()), protection=record.get("protection"))
    workflow.require(record == expected, "Git author source observation changed")
    if record.get("protected_paths"):
        load("git_protected_baselines").verify(record["protection"], contract, value, repo, phase_id, record["source"],
                                               record["protected_paths"], workflow=workflow, deadline=deadline)
    return record["source"]


def require_current(record, contract, value, repo, phase_id, *, workflow, deadline=None):
    expected = verify(record, contract, value, repo, phase_id, workflow=workflow, deadline=deadline)
    current = inventory.capture(value["repo_paths"][repo], Path(contract).parent, value, repo,
                                workflow=workflow, deadline=deadline)
    workflow.require(workflow.state.same_source(expected, current, workflow.repo_read_excludes(value, repo)),
                     "Git author source changed after phase start")


def verify_retry_chain(contract, value, repo, phase, *, workflow):
    reference = phase.get("repair_source", {}).get("implementation_retry")
    if reference is None:
        return
    workflow.require(isinstance(reference, dict) and set(reference) == {"path", "sha256"}
                     and workflow.guarded_sha(reference["path"], value) == reference["sha256"], "Git retry decision changed")
    previous_path = Path(phase["previous_state_path"])
    previous = workflow.guarded_load(previous_path, value)
    metadata_path = Path(contract).parent / "run.json"
    metadata_hash = workflow.guarded_sha(metadata_path, value)
    handoff_ref = None
    if (value.get("telemetry_policy", {}).get("agent_handoff_binding_required")
            and any(item.get("consumer") == repo for item in value.get("repo_handoffs", []))):
        handoff = workflow.repo_handoffs.validate_capture(value, repo, previous_path, previous, workflow=workflow,
            journal=workflow.agent_implementation_proof_module.agent.operation_journal, current=True, as_of=phase["at"])
        handoff_ref = {"path": handoff["handoff_path"], "sha256": handoff["handoff_sha256"]}
    workflow.agent_implementation_proof_module.prior_retry_paths(contract, value, repo, previous_path, previous,
        phase["phase_id"], phase, metadata_hash, access=workflow.implementation_proof_access(),
        handoff_workflow=workflow if handoff_ref else None, handoff_reference=handoff_ref)


def verify_binding(record, value, repo, phase_id, contract_sha, inventory_ref, initial, *, state, require):
    require(isinstance(record, dict), "Missing Git author source")
    source = record.get("source")
    inventory.validate_manifest(initial, state=state)
    inventory.validate_manifest(source, state=state)
    expected = {"schema_version": 1, "run_id": value["run_id"], "repo": repo, "phase_id": phase_id,
                "contract_sha256": contract_sha, "inventory": inventory_ref, "source": source}
    protected = record.get("protected_paths")
    if protected:
        require(isinstance(protected, list) and all(isinstance(item, str) for item in protected)
                and protected == sorted(set(protected)) and isinstance(record.get("protection"), dict),
                "Invalid protected Git source binding")
        expected.update(protected_paths=protected, protection=record["protection"])
    require(record == expected and source["repo_path"] == initial["repo_path"] and source["head"] == initial["head"],
            "Git author source binding changed")
    return source


def last_recorded_source(contract, value, repo, *, workflow):
    events = workflow.history(Path(contract).parent / repo, value)
    workflow.require(events, "Missing Git worktree history")
    initial = genesis(contract, value, repo, workflow=workflow)
    latest = events[-1][2]
    workflow.require(latest.get("git_worktree_inventory_path") == initial["path"]
                     and latest.get("git_worktree_inventory_sha256") == initial["sha256"]
                     and isinstance(latest.get("scope"), list), "Git worktree state binding changed")
    path = latest.get("git_worktree_observation_path")
    if path is None:
        workflow.require(len(events) == 1, "Missing Git worktree observation")
        return {"source": initial["source"], "unowned_paths": [], "protected_paths": []}
    workflow.require(latest.get("artifact_hashes", {}).get(path) == workflow.guarded_sha(path, value),
                     "Git worktree observation changed")
    record = workflow.guarded_load(path, value)
    target = Path(path)
    workflow.require(target.is_absolute() and target.parent == Path(contract).parent / repo / "git-inventory-observations"
                     and isinstance(record, dict)
                     and set(record) == {"schema_version", "run_id", "repo", "inventory_sha256", "source"}
                     and record.get("schema_version") == 1 and record.get("run_id") == value["run_id"]
                     and record.get("repo") == repo and record.get("inventory_sha256") == initial["sha256"]
                     and target.name == "source-" + workflow.state.digest(record) + ".json",
                     "Invalid Git worktree observation binding")
    inventory.validate_manifest(record.get("source"), state=workflow.state)
    unowned, protected = inventory.classify_unowned(initial["source"], record["source"], latest["scope"],
        workflow.event_manifest(value, repo, latest), state=workflow.state, read_excludes=workflow.repo_read_excludes(value, repo))
    workflow.require((not unowned and not latest.get("git_worktree_unowned_paths"))
                     or (latest.get("status") == "blocked" and latest.get("git_worktree_unowned_paths") == unowned),
                     "Git worktree ownership observation changed")
    workflow.require(latest.get("git_worktree_protected_paths", []) == protected, "Git protected paths changed")
    return {"source": record["source"], "unowned_paths": sorted(set(unowned) | set(protected)),
            "protected_paths": protected}


def require_first_touch(record, path, current, *, names, state, require):
    key = names.key(path)
    require(key not in names.keys(record["unowned_paths"]), "Git first-touch path has unresolved user work")
    expected = names.files(record["source"]["files"]).get(key, state.MISSING)
    require(current == expected, "Git first-touch source changed after its recorded state")


def require_repair_predecessor(record, current, *, state, read_excludes, require, decision=None):
    require(not (set(record["unowned_paths"]) - set(record.get("protected_paths", []))),
            "Git repair predecessor contains unresolved user work in visible source")
    previous = record["source"]
    inventory.validate_manifest(previous, state=state)
    inventory.validate_manifest(current, state=state)
    require(previous["repo_path"] == current["repo_path"] and previous["head"] == current["head"],
            "Git repair source identity changed")
    if decision is None:
        require(state.same_source(previous, current, read_excludes), "Git repair source changed after its recorded state")
        return
    require(isinstance(decision, dict) and isinstance(decision.get("scope"), list)
            and isinstance(decision.get("source"), dict), "Invalid Git repair retry decision")
    names = state.PathNames(previous["repo_path"], read_excludes)
    changed = names.changed(previous, current, missing=state.MISSING)
    require(changed <= names.keys(decision["scope"]), "Git repair retry changed outside its recorded scope")
    inventory.require_scoped_projection(current, decision["source"], state=state, read_excludes=read_excludes)


def require_protected_drift(previous, current, protected, scoped, *, state, read_excludes, require):
    inventory.validate_manifest(previous, state=state)
    inventory.validate_manifest(current, state=state)
    inventory.require_scoped_projection(current, scoped, state=state, read_excludes=read_excludes)
    require(previous["repo_path"] == current["repo_path"] and previous["head"] == current["head"],
            "Git protected source identity changed")
    before, after = previous["files"], current["files"]
    changed = {path for path in before.keys() | after.keys()
               if before.get(path, state.MISSING) != after.get(path, state.MISSING)}
    require(changed <= set(protected) and not changed & set(scoped["files"]),
            "Git source changed outside protected paths")


def require_retry_boundary(expected, current, *, state, read_excludes, require):
    inventory.validate_manifest(expected, state=state)
    inventory.validate_manifest(current, state=state)
    require(state.same_source(expected, current, read_excludes), "Git author retry source changed before phase start")
