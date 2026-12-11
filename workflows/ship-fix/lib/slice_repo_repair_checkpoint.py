"""Prepare source-bound slice checkpoints for an authorized repository repair."""

from datetime import datetime, timezone
from contextlib import ExitStack
from pathlib import Path
import importlib.util
import os


spec = importlib.util.spec_from_file_location(
    "ship_slice_repo_repair_checkpoint_authorization",
    Path(__file__).with_name("slice_repo_repair_authorization.py"),
)
authorization = importlib.util.module_from_spec(spec)
spec.loader.exec_module(authorization)


def derive(contract_path, repo, authorization_path, authorization_sha, slice_id, start_manifest, *, workflow,
           allow_pending_edits=False, pending_paths=()):
    """Describe the next repair without changing source or certifying an operation."""
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    auth = authorization.verify_historical(contract, repo, authorization_path, authorization_sha, workflow=workflow)
    order = auth["execution_order"]
    workflow.require(slice_id in order, "Slice is not authorized for repository repair")
    target_index = order.index(slice_id)
    repo_history = workflow.history(contract.parent / repo, value)
    workflow.require(repo_history and str(repo_history[-1][1]) == auth["previous_state_path"]
                     and workflow.guarded_sha(repo_history[-1][1], value) == auth["previous_state_sha256"],
                     "Repository review state changed before slice checkpoint")
    siblings = {}
    prior_accepted_paths = set()
    target_event = target_path = None
    for identifier, original in auth["starting_slices"].items():
        history = workflow.history(contract.parent / repo / "slices" / identifier, value)
        workflow.require(history and history[-1][2].get("status") == "accepted", "Integration slice is not accepted")
        path, event = history[-1][1:]
        digest = workflow.guarded_sha(path, value)
        workflow.audit_slice_history(str(contract), repo, identifier, strict=True)
        if identifier in order[:target_index]:
            workflow.require(digest != original["state_sha256"], "Earlier integration slice has not been reaccepted")
            checkpoint_path = event.get("integration_path")
            workflow.require(isinstance(checkpoint_path, str), "Earlier integration slice lacks its checkpoint")
            checkpoint = workflow.guarded_load(checkpoint_path, value)
            workflow.require(checkpoint.get("authorization_path") == str(authorization_path)
                             and checkpoint.get("authorization_sha256") == authorization_sha,
                             "Earlier integration slice belongs to another authorization")
            prior_accepted_paths.update(event.get("touched", []))
        else:
            workflow.require(str(path) == original["state_path"] and digest == original["state_sha256"],
                             "Slice changed before its authorized integration")
        if identifier == slice_id:
            target_path, target_event = path, event
        else:
            siblings[identifier] = {"path": str(path), "sha256": digest}
    workflow.require(target_event is not None, "Missing target slice")
    start = Path(start_manifest)
    workflow.require(start.is_absolute() and workflow.guarded_resolve(start, value).is_relative_to(
        workflow.guarded_resolve(contract.parent, value)), "Integration source must be run-local")
    source = workflow.manifest(value, repo, str(start))
    reviewed = repo_history[-1][2]
    scope = sorted(set(reviewed.get("scope", [])) | set(reviewed.get("source_scope", [])) | prior_accepted_paths)
    names = workflow.source_names(value, repo)
    if allow_pending_edits:
        current = workflow.state.capture(value["repo_paths"][repo], scope, reviewed.get("excludes", []),
                                         workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
        workflow.require(current["head"] == source["head"] and names.changed(source, current) <=
                         names.keys(auth["edit_paths"].get(slice_id, [])) | names.keys(pending_paths),
                         "Pending integration changed outside its authorized paths")
    else:
        workflow.fresh(value, repo, str(start), scope, reviewed.get("excludes", []))
    original_source = workflow.manifest(value, repo, auth["start_manifest_path"])
    workflow.require(original_source["head"] == source["head"], "Integration source HEAD changed")
    allowed = {name for identifier in order[:target_index] for name in auth["edit_paths"].get(identifier, [])}
    allowed.update(prior_accepted_paths)
    workflow.require(names.changed(original_source, source) <= names.keys(allowed),
                     "Integration source changed outside earlier authorized repairs")
    for identifier, original in auth["starting_slices"].items():
        history = workflow.history(contract.parent / repo / "slices" / identifier, value)
        accepted = history[-1][2]
        accepted_source = workflow.manifest(value, repo, accepted["source_manifest"])
        current_files, accepted_files = names.files(source["files"]), names.files(accepted_source["files"])
        workflow.require(all(current_files.get(name, workflow.state.MISSING) == accepted_files.get(name, workflow.state.MISSING)
                             for name in names.keys(accepted["touched"])),
                         "Slice source differs from its accepted state")
    mode = "repair" if slice_id in auth["edit_paths"] else "dependency-recheck"
    return {"schema_version": workflow.VERSION, "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
            "mode": mode, "user_authorization": auth["user_authorization"],
            "author_agent_id": target_event["author_agent_id"], "previous_state_path": str(target_path),
            "previous_state_sha256": workflow.guarded_sha(target_path, value), "contract_sha256": auth["contract_sha256"],
            "schedule_sha256": auth["schedule_sha256"], "authorization_path": str(authorization_path),
            "authorization_sha256": authorization_sha, "start_manifest": str(start),
            "start_manifest_sha256": workflow.guarded_sha(start, value), "at": datetime.now(timezone.utc).isoformat(),
            "slice_states": siblings}


def verify_current(contract_path, repo, slice_id, path, expected_sha, *, workflow):
    """Verify a checkpoint against the unchanged source while already holding its locks."""
    contract, path = Path(contract_path), Path(path)
    value = workflow.contract(str(contract))
    workflow.require(path.is_absolute() and workflow.guarded_sha(path, value) == expected_sha,
                     "Integration checkpoint changed")
    saved = workflow.guarded_load(path, value)
    workflow.require(isinstance(saved, dict) and isinstance(saved.get("authorization_path"), str)
                     and isinstance(saved.get("authorization_sha256"), str) and isinstance(saved.get("start_manifest"), str),
                     "Invalid integration checkpoint")
    auth = authorization.verify_historical(contract, repo, saved["authorization_path"], saved["authorization_sha256"],
                                           workflow=workflow)
    directory = (workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "review-checkpoints" /
                 auth["previous_state_sha256"])
    workflow.require(workflow.guarded_resolve(path, value) == directory / (slice_id + ".json"),
                     "Invalid integration checkpoint location")
    expected = derive(contract, repo, saved["authorization_path"], saved["authorization_sha256"], slice_id,
                      saved["start_manifest"], workflow=workflow)
    expected["at"] = saved.get("at")
    reviewed = workflow.guarded_load(auth["previous_state_path"], value)
    workflow.require(saved == expected and workflow.timestamp(reviewed["at"]) <= workflow.timestamp(saved["at"])
                     <= datetime.now(timezone.utc), "Integration checkpoint differs from its authorization")
    return saved


def publish(contract_path, repo, slice_id, *, workflow, journal):
    """Publish an idempotent checkpoint after capturing source under repository locks."""
    contract = Path(contract_path)
    initial = workflow.contract(str(contract))
    events = workflow.history(contract.parent / repo, initial)
    workflow.require(events and events[-1][2].get("status") == "needs-fix", "Slice repo repair requires needs-fix")
    auth_path = (workflow.guarded_resolve(contract.parent.absolute(), initial) / repo / "review-authorizations" /
                 (workflow.guarded_sha(events[-1][1], initial) + ".json"))
    workflow.guard_path(auth_path, initial)
    if workflow.guarded_exists(auth_path, initial):
        granted = {"status": "ready", "path": str(auth_path), "sha256": workflow.guarded_sha(auth_path, initial)}
    else:
        granted = authorization.publish(contract, repo, workflow=workflow, journal=journal)
        if granted["status"] != "ready":
            return granted
    locks = workflow.repo_handoffs.consumer_locks(initial, repo, workflow=workflow, journal=journal)
    operations = workflow.guarded_resolve(contract.parent.absolute(), initial) / "operations"
    deadline = journal.autonomous_deadline(str(contract)) if workflow.guarded_exists(operations / "scheduler-start.json", initial) else None
    workflow.require(deadline is not None or not any(workflow.guarded_exists(operations / name, initial)
                     for name in ("scheduler.lock", "supervisor-config.json")), "Autonomous deadline binding is missing")
    with ExitStack() as stack:
        for descriptor in journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None):
            stack.callback(os.close, descriptor)
        with workflow.prepare_run_artifact(str(contract), repo):
            value = workflow.contract(str(contract))
            auth = authorization.verify_historical(contract, repo, granted["path"], granted["sha256"], workflow=workflow)
            workflow.require(slice_id in auth["execution_order"], "Slice is not authorized for repository repair")
            previous = workflow.guarded_load(auth["previous_state_path"], value)
            scope = set(previous.get("scope", [])) | set(previous.get("source_scope", []))
            order = auth["execution_order"]
            for earlier in order[:order.index(slice_id)]:
                rows = workflow.history(contract.parent / repo / "slices" / earlier, value)
                workflow.require(rows and rows[-1][2].get("status") == "accepted",
                                 "Earlier integration slice is not accepted")
                workflow.audit_slice_history(str(contract), repo, earlier, strict=True)
                prior = rows[-1][2]
                workflow.require(isinstance(prior.get("integration_path"), str),
                                 "Earlier integration slice lacks its checkpoint")
                prior_checkpoint = workflow.guarded_load(prior["integration_path"], value)
                workflow.require(prior_checkpoint.get("authorization_path") == granted["path"]
                                 and prior_checkpoint.get("authorization_sha256") == granted["sha256"],
                                 "Earlier integration slice belongs to another authorization")
                scope.update(prior.get("touched", []))
            scope = sorted(scope)
            directory = workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "review-checkpoints" / auth["previous_state_sha256"]
            path = directory / (slice_id + ".json")
            workflow.guard_path(path, value)
            if workflow.guarded_exists(path, value):
                saved = workflow.guarded_load(path, value)
                workflow.require(isinstance(saved, dict) and isinstance(saved.get("start_manifest"), str),
                                 "Invalid integration checkpoint")
                original = workflow.manifest(value, repo, saved["start_manifest"])
                current = workflow.state.capture(value["repo_paths"][repo], scope, previous.get("excludes", []),
                                                 workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
                names = workflow.source_names(value, repo)
                changes = names.changed(original, current)
                pending_paths = []
                if (changes - names.keys(auth["edit_paths"].get(slice_id, []))
                        and workflow.guarded_exists(Path(value["repo_paths"][repo]) / ".git", value)):
                    source = Path(__file__).with_name("git_slice_pending.py")
                    spec = importlib.util.spec_from_file_location("ship_git_pending_checkpoint", source)
                    pending = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(pending)
                    pending_paths = pending.allowed(contract, value, repo, slice_id, path,
                        workflow.guarded_sha(path, value), saved, auth, datetime.now(timezone.utc).isoformat(), workflow=workflow)
                record = derive(contract, repo, granted["path"], granted["sha256"], slice_id,
                                saved["start_manifest"], workflow=workflow, allow_pending_edits=True,
                                pending_paths=pending_paths)
                record["at"] = saved.get("at")
                workflow.require(workflow.timestamp(previous["at"]) <= workflow.timestamp(record["at"])
                                 <= datetime.now(timezone.utc) and saved == record, "Integration checkpoint changed")
                workflow.require(current["head"] == original["head"] and changes <=
                                 names.keys(auth["edit_paths"].get(slice_id, [])) | names.keys(pending_paths),
                                 "Pending integration changed outside its authorized paths")
                return {"status": "pending-edits" if changes else "ready", "path": str(path),
                        "sha256": workflow.guarded_sha(path, value), "record": saved}
            source = workflow.state.capture(value["repo_paths"][repo], scope, previous.get("excludes", []),
                                            workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
            source_path = directory / ("source-" + source["fingerprint"] + ".json")
            for item in (directory, source_path, path):
                workflow.guard_path(item, value)
            with workflow.state.open_directory(directory, create=True):
                pass
            try:
                journal.publish(source_path, source, policy_contract=str(contract))
            except FileExistsError:
                workflow.require(workflow.guarded_load(source_path, value) == source, "Integration source capture changed")
            record = derive(contract, repo, granted["path"], granted["sha256"], slice_id, source_path, workflow=workflow)
            workflow.require(workflow.timestamp(previous["at"]) <= workflow.timestamp(record["at"])
                             <= datetime.now(timezone.utc), "Invalid integration checkpoint time")
            try:
                journal.publish(path, record, policy_contract=str(contract))
            except FileExistsError:
                workflow.require(workflow.guarded_load(path, value) == record, "Integration checkpoint changed")
            workflow.fresh(value, repo, str(source_path), scope, previous.get("excludes", []))
            return {"status": "ready", "path": str(path), "sha256": workflow.guarded_sha(path, value), "record": record}
