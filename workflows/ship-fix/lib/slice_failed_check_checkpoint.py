"""Capture the ordered source and original author for a failed-check repair."""

from contextlib import ExitStack
from datetime import datetime, timezone
import importlib.util
import os
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_failed_check_checkpoint_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def derive(contract, value, repo, slice_id, reserved, start_manifest, *, workflow):
    """Check every sibling and the full source before this slice's turn."""
    auth = reserved["authorization"]
    order = auth["execution_order"]
    workflow.require(slice_id in order, "Slice is not selected for failed-check repair")
    index = order.index(slice_id)
    previous = workflow.guarded_load(auth["previous_state_path"], value)
    source = workflow.manifest(value, repo, str(start_manifest))
    original_source = workflow.manifest(value, repo, auth["start_manifest_path"])
    names = workflow.source_names(value, repo)
    siblings, earlier_paths, target_path, target = {}, set(), None, None
    for identifier, original in auth["starting_slices"].items():
        rows = workflow.history(contract.parent / repo / "slices" / identifier, value)
        workflow.require(rows and rows[-1][2].get("status") == "accepted", "Failed-check slice is not accepted")
        path, event = rows[-1][1:]
        digest = workflow.guarded_sha(path, value)
        workflow.audit_slice_history(str(contract), repo, identifier, strict=True)
        workflow.require(event.get("author_agent_id") == original["author_agent_id"], "Original slice author changed")
        if identifier in order[:index]:
            workflow.require(digest != original["state_sha256"] and isinstance(event.get("integration_path"), str),
                             "Earlier failed-check slice has not been reaccepted")
            prior_path = event["integration_path"]
            prior = verify_historical(contract, repo, identifier, prior_path, workflow.guarded_sha(prior_path, value),
                                      workflow=workflow)
            workflow.require(prior["authorization_path"] == reserved["reference"]["path"]
                             and prior["authorization_sha256"] == reserved["reference"]["sha256"],
                             "Earlier slice belongs to another failed-check repair")
            earlier_paths.update(event.get("touched", []))
        else:
            workflow.require(str(path) == original["state_path"] and digest == original["state_sha256"],
                             "Slice changed before its failed-check turn")
        accepted = workflow.manifest(value, repo, event["source_manifest"])
        actual, expected = names.files(source["files"]), names.files(accepted["files"])
        workflow.require(all(actual.get(key, workflow.state.MISSING) == expected.get(key, workflow.state.MISSING)
                             for key in names.keys(event["touched"])), "Source differs from an accepted slice")
        if identifier == slice_id:
            target_path, target = path, event
        else:
            siblings[identifier] = {"path": str(path), "sha256": digest}
    workflow.require(target is not None and source["head"] == original_source["head"]
                     and names.changed(original_source, source) <= names.keys(earlier_paths),
                     "Failed-check source changed outside earlier accepted work")
    scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])) | earlier_paths)
    workflow.fresh(value, repo, str(start_manifest), scope, previous.get("excludes", []))
    return {"schema_version": workflow.VERSION, "kind": "autonomous-slice-failed-check-checkpoint-v1",
            "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
            "mode": "repair" if slice_id in auth["write_scopes"] else "dependency-recheck",
            "user_authorization": auth["user_authorization"], "author_agent_id": target["author_agent_id"],
            "previous_state_path": str(target_path), "previous_state_sha256": workflow.guarded_sha(target_path, value),
            "contract_sha256": auth["contract_sha256"], "schedule_sha256": auth["schedule_sha256"],
            "authorization_path": reserved["reference"]["path"], "authorization_sha256": reserved["reference"]["sha256"],
            "reservation_path": reserved["path"], "reservation_sha256": reserved["sha256"],
            "start_manifest": str(start_manifest), "start_manifest_sha256": workflow.guarded_sha(start_manifest, value),
            "slice_states": siblings, "at": datetime.now(timezone.utc).isoformat()}


def publish(contract_path, repo, slice_id, *, attribution=None):
    attribution = attribution or load("slice_failed_check_attribution")
    workflow, journal = attribution.workflow, attribution.journal
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    reservation = load("slice_failed_check_reservation")
    reserved = reservation.pending(contract, repo, attribution=attribution)
    workflow.require(reserved is not None, "Failed-check repair has no reserved attempt")
    workflow.require(reserved["authorization"].get("kind") == "autonomous-slice-failed-check-v2",
                     "Historical failed-check authorization cannot authorize a new writer")
    workflow.require(slice_id in reserved["authorization"]["execution_order"], "Slice is not selected for failed-check repair")
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    deadline = journal.autonomous_deadline(str(contract))
    with ExitStack() as stack:
        for descriptor in journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None):
            stack.callback(os.close, descriptor)
        with workflow.prepare_run_artifact(str(contract), repo):
            current = reservation.pending(contract, repo, attribution=attribution)
            workflow.require(current == reserved, "Failed-check reservation changed")
            auth = current["authorization"]
            previous = workflow.guarded_load(auth["previous_state_path"], value)
            scope = set(previous.get("scope", [])) | set(previous.get("source_scope", []))
            for earlier in auth["execution_order"][:auth["execution_order"].index(slice_id)]:
                rows = workflow.history(contract.parent / repo / "slices" / earlier, value)
                workflow.require(rows and rows[-1][2].get("status") == "accepted", "Earlier slice is not accepted")
                original = auth["starting_slices"][earlier]
                earlier_event = rows[-1][2]
                workflow.require(workflow.guarded_sha(rows[-1][1], value) != original["state_sha256"]
                                 and isinstance(earlier_event.get("integration_path"), str),
                                 "Earlier failed-check slice has not been reaccepted")
                prior_path = earlier_event["integration_path"]
                prior = verify_historical(contract, repo, earlier, prior_path, workflow.guarded_sha(prior_path, value),
                                          workflow=workflow)
                workflow.require(prior["authorization_path"] == current["reference"]["path"]
                                 and prior["authorization_sha256"] == current["reference"]["sha256"],
                                 "Earlier slice belongs to another failed-check repair")
                scope.update(rows[-1][2].get("touched", []))
            source = workflow.state.capture(value["repo_paths"][repo], sorted(scope), previous.get("excludes", []),
                                            workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
            names = workflow.source_names(value, repo)
            original_source = workflow.manifest(value, repo, auth["start_manifest_path"])
            earlier_ids = set(auth["execution_order"][:auth["execution_order"].index(slice_id)])
            earlier_paths = set()
            for identifier, original in auth["starting_slices"].items():
                rows = workflow.history(contract.parent / repo / "slices" / identifier, value)
                workflow.require(rows and rows[-1][2].get("status") == "accepted", "Failed-check slice is not accepted")
                workflow.audit_slice_history(str(contract), repo, identifier, strict=True)
                event = rows[-1][2]
                workflow.require(event.get("author_agent_id") == original["author_agent_id"], "Original slice author changed")
                if identifier in earlier_ids:
                    earlier_paths.update(event.get("touched", []))
                else:
                    workflow.require(str(rows[-1][1]) == original["state_path"]
                                     and workflow.guarded_sha(rows[-1][1], value) == original["state_sha256"],
                                     "Slice changed before its failed-check turn")
                accepted = workflow.manifest(value, repo, event["source_manifest"])
                actual, expected = names.files(source["files"]), names.files(accepted["files"])
                workflow.require(all(actual.get(key, workflow.state.MISSING) == expected.get(key, workflow.state.MISSING)
                                     for key in names.keys(event["touched"])), "Source differs from an accepted slice")
            workflow.require(source["head"] == original_source["head"]
                             and names.changed(original_source, source) <= names.keys(earlier_paths),
                             "Failed-check source changed outside earlier accepted work")
            directory = (workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "failed-check-checkpoints" /
                         auth["previous_state_sha256"])
            source_path, path = directory / (slice_id + "-source.json"), directory / (slice_id + ".json")
            for candidate in (directory, source_path, path):
                workflow.guard_path(candidate, value)
            with workflow.state.open_directory(directory, create=True):
                pass
            try:
                journal.publish(source_path, source, policy_contract=str(contract))
            except FileExistsError:
                workflow.require(workflow.guarded_load(source_path, value) == source, "Failed-check checkpoint source changed")
            record = derive(contract, value, repo, slice_id, current, source_path, workflow=workflow)
            if workflow.guarded_exists(path, value):
                saved = workflow.guarded_load(path, value)
                record["at"] = saved.get("at") if isinstance(saved, dict) else None
            target = workflow.guarded_load(record["previous_state_path"], value)
            workflow.require(workflow.timestamp(target["at"]) <= workflow.timestamp(record["at"]) <= datetime.now(timezone.utc),
                             "Failed-check checkpoint has an invalid time")
            try:
                journal.publish(path, record, policy_contract=str(contract))
            except FileExistsError:
                workflow.require(workflow.guarded_load(path, value) == record, "Failed-check checkpoint changed")
            return {"status": "ready", "path": str(path), "sha256": workflow.guarded_sha(path, value), "record": record}


def verify_historical(contract_path, repo, slice_id, path, expected_sha, *, workflow, slice_cache=None):
    """Reconstruct a checkpoint using only its immutable source and prior history."""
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
                     "Historical failed-check checkpoint changed")
    saved = workflow.guarded_load(path, value)
    workflow.require(isinstance(saved, dict) and isinstance(saved.get("reservation_path"), str)
                     and isinstance(saved.get("reservation_sha256"), str), "Invalid failed-check checkpoint")
    reserved = load("slice_failed_check_reservation").verify_historical(contract, repo, saved["reservation_path"],
                                                                        saved["reservation_sha256"])
    auth = reserved["authorization"]
    workflow.require(saved.get("authorization_path") == reserved["reference"]["path"]
                     and saved.get("authorization_sha256") == reserved["reference"]["sha256"],
                     "Historical checkpoint reservation differs")
    directory = (workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "failed-check-checkpoints" /
                 auth["previous_state_sha256"])
    workflow.require(workflow.guarded_resolve(path, value) == directory / (slice_id + ".json")
                     and saved.get("start_manifest") == str(directory / (slice_id + "-source.json"))
                     and workflow.guarded_sha(saved["start_manifest"], value) == saved.get("start_manifest_sha256"),
                     "Historical failed-check checkpoint path or source changed")
    order = auth["execution_order"]
    workflow.require(slice_id in order and isinstance(saved.get("slice_states"), dict)
                     and set(saved["slice_states"]) == set(auth["starting_slices"]) - {slice_id},
                     "Historical failed-check slice references differ")
    index = order.index(slice_id)
    source = workflow.manifest(value, repo, saved["start_manifest"])
    original_source = workflow.manifest(value, repo, auth["start_manifest_path"])
    workflow.require(workflow.guarded_sha(auth["start_manifest_path"], value) == auth["start_manifest_sha256"]
                     and source["head"] == original_source["head"], "Historical failed-check source identity changed")
    names = workflow.source_names(value, repo)
    earlier_paths, target_path, target = set(), None, None
    for identifier, original in auth["starting_slices"].items():
        reference = ({"path": saved.get("previous_state_path"), "sha256": saved.get("previous_state_sha256")}
                     if identifier == slice_id else saved["slice_states"][identifier])
        workflow.require(isinstance(reference, dict) and set(reference) == {"path", "sha256"},
                         "Invalid historical failed-check slice reference")
        rows = workflow.history(contract.parent / repo / "slices" / identifier, value)
        matches = [row for row in rows if str(row[1]) == reference["path"]]
        workflow.require(len(matches) == 1 and matches[0][2].get("status") == "accepted"
                         and workflow.guarded_sha(matches[0][1], value) == reference["sha256"]
                         and matches[0][2].get("author_agent_id") == original["author_agent_id"],
                         "Historical failed-check slice or author changed")
        audited = workflow.audit_slice_history(str(contract), repo, identifier, strict=True,
                                               upto_state=reference["path"], cache=slice_cache)
        workflow.require(audited["state_sha256"] == reference["sha256"], "Historical slice audit differs")
        event = matches[0][2]
        workflow.require(workflow.timestamp(event["at"]) <= workflow.timestamp(saved.get("at")),
                         "Historical failed-check checkpoint predates an accepted slice")
        if identifier in order[:index]:
            workflow.require(reference["sha256"] != original["state_sha256"] and isinstance(event.get("integration_path"), str),
                             "Earlier failed-check slice was not reaccepted")
            prior = workflow.guarded_load(event["integration_path"], value)
            workflow.require(prior.get("authorization_path") == saved["authorization_path"]
                             and prior.get("authorization_sha256") == saved["authorization_sha256"],
                             "Earlier slice belongs to another failed-check repair")
            earlier_paths.update(event.get("touched", []))
        else:
            workflow.require(reference["path"] == original["state_path"] and reference["sha256"] == original["state_sha256"],
                             "Historical slice changed before its turn")
        accepted = workflow.manifest(value, repo, event["source_manifest"])
        actual, expected = names.files(source["files"]), names.files(accepted["files"])
        workflow.require(all(actual.get(key, workflow.state.MISSING) == expected.get(key, workflow.state.MISSING)
                             for key in names.keys(event["touched"])), "Historical source differs from a slice")
        if identifier == slice_id:
            target_path, target = matches[0][1], event
    workflow.require(target is not None and names.changed(original_source, source) <= names.keys(earlier_paths),
                     "Historical source exceeds earlier accepted work")
    expected = {"schema_version": workflow.VERSION, "kind": "autonomous-slice-failed-check-checkpoint-v1",
                "run_id": value["run_id"], "repo": repo, "slice_id": slice_id,
                "mode": "repair" if slice_id in auth["write_scopes"] else "dependency-recheck",
                "user_authorization": auth["user_authorization"], "author_agent_id": target["author_agent_id"],
                "previous_state_path": str(target_path), "previous_state_sha256": workflow.guarded_sha(target_path, value),
                "contract_sha256": auth["contract_sha256"], "schedule_sha256": auth["schedule_sha256"],
                "authorization_path": saved["authorization_path"], "authorization_sha256": saved["authorization_sha256"],
                "reservation_path": reserved["path"], "reservation_sha256": reserved["sha256"],
                "start_manifest": saved["start_manifest"], "start_manifest_sha256": saved["start_manifest_sha256"],
                "slice_states": saved["slice_states"], "at": saved.get("at")}
    reserved_event = workflow.guarded_load(reserved["path"], value)
    workflow.require(saved == expected and workflow.timestamp(target["at"]) <= workflow.timestamp(saved["at"])
                     and workflow.timestamp(reserved_event["at"]) <= workflow.timestamp(saved["at"])
                     <= datetime.now(timezone.utc), "Historical failed-check checkpoint differs from its authority")
    return saved


def verify_current(contract_path, repo, slice_id, path, expected_sha, *, attribution=None):
    attribution = attribution or load("slice_failed_check_attribution")
    workflow = attribution.workflow
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    saved = verify_historical(contract, repo, slice_id, path, expected_sha, workflow=workflow)
    reserved = load("slice_failed_check_reservation").pending(contract, repo, attribution=attribution)
    workflow.require(reserved is not None and reserved["path"] == saved["reservation_path"]
                     and reserved["sha256"] == saved["reservation_sha256"], "Failed-check reservation is not current")
    workflow.require(reserved["authorization"].get("kind") == "autonomous-slice-failed-check-v2",
                     "Historical failed-check authorization cannot authorize a new writer")
    expected = derive(contract, value, repo, slice_id, reserved, saved["start_manifest"], workflow=workflow)
    expected["at"] = saved["at"]
    workflow.require(saved == expected, "Failed-check checkpoint differs from the current source")
    return saved
