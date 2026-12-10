"""Bind the next sliced plan-gap operation to accepted authors and source."""

from datetime import datetime, timezone
from contextlib import ExitStack
import importlib.util
import os
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_plan_gap_checkpoint_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def derive(contract_path, repo, authorization_path, authorization_sha, slice_id, start_manifest, *, workflow,
           pending_paths=None):
    """Recheck accepted siblings and all earlier changes before the next author."""
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    auth = load("slice_plan_gap_authorization").verify_historical(contract, repo, authorization_path,
                                                                   authorization_sha, workflow=workflow)
    reserved = load("slice_plan_gap_reservation").pending(contract, repo, workflow=workflow)
    workflow.require(reserved and reserved["record"]["authorization_path"] == str(authorization_path)
                     and reserved["record"]["authorization_sha256"] == authorization_sha,
                     "Slice plan-gap checkpoint requires its reserved pass")
    order = auth["execution_order"]
    workflow.require(slice_id in order, "Slice is not authorized for this plan gap")
    target_index = order.index(slice_id)
    repo_history = workflow.history(contract.parent / repo, value)
    workflow.require(repo_history and reserved["record"]["state_path"] == auth["previous_state_path"]
                     and reserved["record"]["state_sha256"] == auth["previous_state_sha256"],
                     "Repository changed before the plan-gap checkpoint")
    siblings, earlier_paths = {}, set()
    target_path = target_event = None
    for identifier, original in auth["starting_slices"].items():
        history = workflow.history(contract.parent / repo / "slices" / identifier, value)
        workflow.require(history and history[-1][2].get("status") == "accepted", "Plan-gap slice is not accepted")
        path, event = history[-1][1:]
        digest = workflow.guarded_sha(path, value)
        workflow.audit_slice_history(str(contract), repo, identifier, strict=True)
        if identifier in order[:target_index]:
            workflow.require(digest != original["state_sha256"], "Earlier plan-gap slice has not been reaccepted")
            prior_path = event.get("integration_path")
            workflow.require(isinstance(prior_path, str), "Earlier plan-gap slice lacks its checkpoint")
            prior = workflow.guarded_load(prior_path, value)
            workflow.require(prior.get("authorization_path") == str(authorization_path)
                             and prior.get("authorization_sha256") == authorization_sha,
                             "Earlier slice belongs to another plan-gap authorization")
            earlier_paths.update(event.get("touched", []))
        else:
            workflow.require(str(path) == original["state_path"] and digest == original["state_sha256"],
                             "Plan-gap slice changed before its turn")
        if identifier == slice_id:
            target_path, target_event = path, event
        else:
            siblings[identifier] = {"path": str(path), "sha256": digest}
    workflow.require(target_event is not None, "Missing plan-gap slice")
    start = Path(start_manifest)
    workflow.require(start.is_absolute() and workflow.guarded_resolve(start, value).is_relative_to(
        workflow.guarded_resolve(contract.parent, value)), "Plan-gap source must be run-local")
    source = workflow.manifest(value, repo, str(start))
    previous = repo_history[-1][2]
    scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])) | earlier_paths)
    names = workflow.source_names(value, repo)
    if pending_paths is None:
        workflow.fresh(value, repo, str(start), scope, previous.get("excludes", []))
    else:
        workflow.require(isinstance(pending_paths, list) and all(isinstance(item, str) for item in pending_paths),
                         "Invalid pending plan-gap paths")
        current = workflow.state.capture(value["repo_paths"][repo], sorted(set(scope) | set(pending_paths)),
                                         previous.get("excludes", []), workflow.repo_read_excludes(value, repo),
                                         policies=workflow.read_policy(value))
        changed = names.changed(source, current, missing=workflow.state.MISSING)
        workflow.require(current["head"] == source["head"] and changed <= names.keys(pending_paths)
                         and all(workflow.in_scope(path, auth["write_scopes"].get(slice_id, []), names)
                                 for path in pending_paths), "Plan-gap phase changed unprepared or unauthorized source")
    original = workflow.manifest(value, repo, auth["start_manifest_path"])
    workflow.require(source["head"] == original["head"] and names.changed(original, source) <= names.keys(earlier_paths),
                     "Plan-gap source changed outside earlier accepted work")
    for identifier in auth["starting_slices"]:
        event = workflow.history(contract.parent / repo / "slices" / identifier, value)[-1][2]
        accepted = workflow.manifest(value, repo, event["source_manifest"])
        current_files, accepted_files = names.files(source["files"]), names.files(accepted["files"])
        workflow.require(all(current_files.get(name, workflow.state.MISSING) == accepted_files.get(name, workflow.state.MISSING)
                             for name in names.keys(event["touched"])), "Plan-gap source differs from an accepted slice")
    mode = "repair" if slice_id in auth["write_scopes"] else "dependency-recheck"
    return {"schema_version": workflow.VERSION, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
            "mode": mode, "user_authorization": auth["user_authorization"], "author_agent_id": target_event["author_agent_id"],
            "previous_state_path": str(target_path), "previous_state_sha256": workflow.guarded_sha(target_path, value),
            "contract_sha256": auth["contract_sha256"], "schedule_sha256": auth["schedule_sha256"],
            "authorization_path": str(authorization_path), "authorization_sha256": authorization_sha,
            "reservation_path": reserved["path"], "reservation_sha256": reserved["sha256"],
            "start_manifest": str(start), "start_manifest_sha256": workflow.guarded_sha(start, value),
            "at": datetime.now(timezone.utc).isoformat(), "slice_states": siblings}


def publish(contract_path, repo, slice_id, *, workflow, journal):
    """Publish an idempotent checkpoint without editing the worktree."""
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    reserved = load("slice_plan_gap_reservation").pending(contract, repo, workflow=workflow)
    workflow.require(reserved is not None, "Slice plan-gap has no reserved pass")
    auth = reserved["authorization"]
    workflow.require(slice_id in auth["execution_order"], "Slice is not authorized for this plan gap")
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    operations = workflow.guarded_resolve(contract.parent.absolute(), value) / "operations"
    deadline = journal.autonomous_deadline(str(contract)) if workflow.guarded_exists(operations / "scheduler-start.json", value) else None
    workflow.require(deadline is not None or not any(workflow.guarded_exists(operations / name, value)
                     for name in ("scheduler.lock", "supervisor-config.json")), "Autonomous deadline binding is missing")
    with ExitStack() as stack:
        for descriptor in journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None):
            stack.callback(os.close, descriptor)
        with workflow.prepare_run_artifact(str(contract), repo):
            value = workflow.contract(str(contract))
            current = load("slice_plan_gap_reservation").pending(contract, repo, workflow=workflow)
            workflow.require(current and current["path"] == reserved["path"] and current["sha256"] == reserved["sha256"],
                             "Slice plan-gap reservation changed")
            auth = current["authorization"]
            previous = workflow.guarded_load(auth["previous_state_path"], value)
            scope = set(previous.get("scope", [])) | set(previous.get("source_scope", []))
            order = auth["execution_order"]
            for earlier in order[:order.index(slice_id)]:
                rows = workflow.history(contract.parent / repo / "slices" / earlier, value)
                workflow.require(rows and rows[-1][2].get("status") == "accepted", "Earlier plan-gap slice is not accepted")
                scope.update(rows[-1][2].get("touched", []))
            source = workflow.state.capture(value["repo_paths"][repo], sorted(scope), previous.get("excludes", []),
                                            workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
            directory = (workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "plan-gap-checkpoints" /
                         auth["previous_state_sha256"])
            source_path, path = directory / (slice_id + "-source.json"), directory / (slice_id + ".json")
            for candidate in (directory, source_path, path):
                workflow.guard_path(candidate, value)
            with workflow.state.open_directory(directory, create=True):
                pass
            try:
                journal.publish(source_path, source, policy_contract=str(contract))
            except FileExistsError:
                workflow.require(workflow.guarded_load(source_path, value) == source, "Plan-gap checkpoint source changed")
            record = derive(contract, repo, current["record"]["authorization_path"],
                            current["record"]["authorization_sha256"], slice_id, source_path, workflow=workflow)
            if workflow.guarded_exists(path, value):
                saved = workflow.guarded_load(path, value)
                record["at"] = saved.get("at") if isinstance(saved, dict) else None
            target = workflow.guarded_load(record["previous_state_path"], value)
            workflow.require(workflow.timestamp(target["at"]) <= workflow.timestamp(record["at"]) <= datetime.now(timezone.utc),
                             "Slice plan-gap checkpoint has an invalid time")
            try:
                journal.publish(path, record, policy_contract=str(contract))
            except FileExistsError:
                workflow.require(workflow.guarded_load(path, value) == record, "Slice plan-gap checkpoint changed")
            return {"status": "ready", "path": str(path), "sha256": workflow.guarded_sha(path, value), "record": record}


def verify_current(contract_path, repo, slice_id, path, expected_sha, *, workflow):
    """Recheck a checkpoint and its source immediately before dispatch."""
    contract, path = Path(contract_path), Path(path)
    value = workflow.contract(str(contract))
    workflow.require(path.is_absolute() and workflow.guarded_sha(path, value) == expected_sha,
                     "Slice plan-gap checkpoint changed")
    saved = workflow.guarded_load(path, value)
    workflow.require(isinstance(saved, dict) and isinstance(saved.get("authorization_path"), str)
                     and isinstance(saved.get("authorization_sha256"), str) and isinstance(saved.get("start_manifest"), str),
                     "Invalid slice plan-gap checkpoint")
    auth = load("slice_plan_gap_authorization").verify_historical(contract, repo, saved["authorization_path"],
        saved["authorization_sha256"], workflow=workflow)
    directory = (workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "plan-gap-checkpoints" /
                 auth["previous_state_sha256"])
    workflow.require(workflow.guarded_resolve(path, value) == directory / (slice_id + ".json"),
                     "Invalid slice plan-gap checkpoint location")
    expected = derive(contract, repo, saved["authorization_path"], saved["authorization_sha256"], slice_id,
                      saved["start_manifest"], workflow=workflow)
    expected["at"] = saved.get("at")
    target = workflow.guarded_load(expected["previous_state_path"], value)
    workflow.require(saved == expected and workflow.timestamp(target["at"]) <= workflow.timestamp(saved["at"])
                     <= datetime.now(timezone.utc), "Slice plan-gap checkpoint differs from its authority")
    return saved


def verify_retry(contract_path, repo, slice_id, path, expected_sha, count, at, *, workflow):
    """Rejoin a failed author only while all recorded partial source remains unchanged."""
    contract, path = Path(contract_path), Path(path)
    value = workflow.contract(str(contract))
    workflow.require(path.is_absolute() and workflow.guarded_sha(path, value) == expected_sha,
                     "Slice plan-gap retry checkpoint changed")
    saved = workflow.guarded_load(path, value)
    workflow.require(isinstance(saved, dict) and type(count) is int and count > 0,
                     "Slice plan-gap retry needs its previous attempt")
    chain = load("slice_plan_gap_retry").validate_chain(contract, value, repo, slice_id, path, expected_sha,
                                                         saved, count, at, workflow=workflow)
    latest, full = chain["source"], chain["full_source"]
    workflow.require(isinstance(full, dict), "Slice plan-gap retry lacks its full previous source")
    current_full = (load("git_slice_inventory").capture(value, repo, workflow=workflow)
                    if full.get("head") is not None or workflow.guarded_exists(Path(value["repo_paths"][repo]) / ".git", value)
                    else workflow.capture_non_git_inventory(value, repo))
    workflow.require(workflow.state.same_source(full, current_full, workflow.repo_read_excludes(value, repo)),
                     "Slice plan-gap source changed after its previous attempt")
    names = workflow.source_names(value, repo)
    load("slice_repo_scope_reconciliation").match_expected(current_full, chain["expected_states"], names, workflow=workflow)
    previous = workflow.guarded_load(saved["previous_state_path"], value)
    paths = sorted(set(latest["files"]) | set(chain["reconciled"]))
    current = workflow.state.capture(value["repo_paths"][repo], paths, previous.get("excludes", []),
                                     workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
    load("slice_repo_scope_reconciliation").match_scoped(current, latest, names, workflow=workflow)
    additional = names.keys(current["files"]) - names.keys(latest["files"])
    workflow.require(additional <= names.keys(chain["reconciled"]), "Slice plan-gap retry source unexpectedly expanded")
    original = workflow.manifest(value, repo, saved["start_manifest"])
    changed = names.changed(original, latest, missing=workflow.state.MISSING)
    pending = sorted(changed | names.keys(chain["reconciled"]))
    expected = derive(contract, repo, saved["authorization_path"], saved["authorization_sha256"], slice_id,
                      saved["start_manifest"], workflow=workflow, pending_paths=pending)
    expected["at"] = saved["at"]
    workflow.require(saved == expected, "Slice plan-gap retry checkpoint differs from its authority")
    return {"checkpoint": saved, "chain": chain}


def verify_historical(contract_path, repo, slice_id, path, expected_sha, *, workflow, slice_cache=None):
    """Replay the original checkpoint without consulting the current worktree."""
    if slice_cache is None:
        slice_cache = workflow.historical_slice_cache()
    if slice_cache is None:
        slice_cache = {}
    with workflow.historical_gate_boundary(slice_cache):
        return _verify_historical(contract_path, repo, slice_id, path, expected_sha, workflow=workflow, slice_cache=slice_cache)


def _verify_historical(contract_path, repo, slice_id, path, expected_sha, *, workflow, slice_cache):
    contract, path = Path(contract_path), Path(path)
    value = workflow.contract(str(contract))
    workflow.require(contract.is_absolute() and path.is_absolute() and workflow.guarded_sha(path, value) == expected_sha,
                     "Historical slice plan-gap checkpoint changed")
    saved = workflow.guarded_load(path, value)
    workflow.require(isinstance(saved, dict) and isinstance(saved.get("authorization_path"), str)
                     and isinstance(saved.get("authorization_sha256"), str), "Invalid historical plan-gap checkpoint")
    auth = load("slice_plan_gap_authorization").verify_historical(contract, repo, saved["authorization_path"],
        saved["authorization_sha256"], workflow=workflow, slice_cache=slice_cache)
    reserved = load("slice_plan_gap_reservation").verify_historical(contract, repo, saved["reservation_path"],
        saved["reservation_sha256"], auth["previous_state_path"], workflow=workflow, slice_cache=slice_cache)
    workflow.require(reserved["record"]["authorization_path"] == saved["authorization_path"]
                     and reserved["record"]["authorization_sha256"] == saved["authorization_sha256"],
                     "Historical plan-gap checkpoint reservation differs")
    directory = (workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "plan-gap-checkpoints" /
                 auth["previous_state_sha256"])
    workflow.require(workflow.guarded_resolve(path, value) == directory / (slice_id + ".json")
                     and saved.get("start_manifest") == str(directory / (slice_id + "-source.json"))
                     and workflow.guarded_sha(saved["start_manifest"], value) == saved.get("start_manifest_sha256"),
                     "Historical plan-gap checkpoint path or source changed")
    order = auth["execution_order"]
    workflow.require(slice_id in order and isinstance(saved.get("slice_states"), dict), "Invalid plan-gap checkpoint slices")
    index = order.index(slice_id)
    expected_siblings = set(auth["starting_slices"]) - {slice_id}
    workflow.require(set(saved["slice_states"]) == expected_siblings, "Historical plan-gap siblings differ")
    source = workflow.manifest(value, repo, saved["start_manifest"])
    original_source = workflow.manifest(value, repo, auth["start_manifest_path"])
    workflow.require(workflow.guarded_sha(auth["start_manifest_path"], value) == auth["start_manifest_sha256"]
                     and source["head"] == original_source["head"], "Historical plan-gap source identity changed")
    names = workflow.source_names(value, repo)
    earlier_paths = set()
    target_path = target_event = None
    for identifier, original in auth["starting_slices"].items():
        ref = ({"path": saved.get("previous_state_path"), "sha256": saved.get("previous_state_sha256")}
               if identifier == slice_id else saved["slice_states"][identifier])
        workflow.require(isinstance(ref, dict) and set(ref) == {"path", "sha256"}, "Invalid historical plan-gap slice reference")
        rows = workflow.history(contract.parent / repo / "slices" / identifier, value)
        matched = [row for row in rows if str(row[1]) == ref["path"]]
        workflow.require(len(matched) == 1 and matched[0][2].get("status") == "accepted"
                         and workflow.guarded_sha(matched[0][1], value) == ref["sha256"]
                         and matched[0][2].get("author_agent_id") == original["author_agent_id"],
                         "Historical plan-gap accepted slice changed")
        audited = workflow.audit_slice_history(str(contract), repo, identifier, strict=True,
                                               upto_state=ref["path"], cache=slice_cache)
        workflow.require(audited["state_sha256"] == ref["sha256"], "Historical plan-gap slice audit differs")
        event = matched[0][2]
        if identifier in order[:index]:
            workflow.require(ref["sha256"] != original["state_sha256"] and isinstance(event.get("integration_path"), str),
                             "Earlier plan-gap slice was not reaccepted")
            prior = workflow.guarded_load(event["integration_path"], value)
            workflow.require(prior.get("authorization_path") == saved["authorization_path"]
                             and prior.get("authorization_sha256") == saved["authorization_sha256"],
                             "Earlier slice belongs to another plan-gap authorization")
            earlier_paths.update(event.get("touched", []))
        else:
            workflow.require(ref["path"] == original["state_path"] and ref["sha256"] == original["state_sha256"],
                             "Historical plan-gap slice changed before its turn")
        accepted = workflow.manifest(value, repo, event["source_manifest"])
        actual_files, accepted_files = names.files(source["files"]), names.files(accepted["files"])
        workflow.require(all(actual_files.get(key, workflow.state.MISSING) == accepted_files.get(key, workflow.state.MISSING)
                             for key in names.keys(event["touched"])), "Historical plan-gap source differs from a slice")
        if identifier == slice_id:
            target_path, target_event = matched[0][1], event
    workflow.require(target_event is not None and names.changed(original_source, source) <= names.keys(earlier_paths),
                     "Historical plan-gap source exceeds earlier accepted work")
    mode = "repair" if slice_id in auth["write_scopes"] else "dependency-recheck"
    expected = {"schema_version": workflow.VERSION, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
                "mode": mode, "user_authorization": auth["user_authorization"], "author_agent_id": target_event["author_agent_id"],
                "previous_state_path": str(target_path), "previous_state_sha256": workflow.guarded_sha(target_path, value),
                "contract_sha256": auth["contract_sha256"], "schedule_sha256": auth["schedule_sha256"],
                "authorization_path": saved["authorization_path"], "authorization_sha256": saved["authorization_sha256"],
                "reservation_path": reserved["path"], "reservation_sha256": reserved["sha256"],
                "start_manifest": saved["start_manifest"], "start_manifest_sha256": saved["start_manifest_sha256"],
                "at": saved.get("at"), "slice_states": saved["slice_states"]}
    workflow.require(saved == expected and workflow.timestamp(target_event["at"]) <= workflow.timestamp(saved["at"])
                     <= datetime.now(timezone.utc), "Historical plan-gap checkpoint differs from its authority")
    return saved
