"""Assemble observed slice repairs into an auditable repository recovery."""

from contextlib import ExitStack
import importlib.util
import os
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_slice_repo_recovery_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


authorization = load("slice_repo_repair_authorization")
reservation = load("slice_repo_repair_reservation")
finding_proofs = load("slice_repo_repair_findings")


def reference(path, value, *, workflow):
    return {"path": str(path), "sha256": workflow.guarded_sha(path, value)}


def prepare(contract_path, repo, authorization_path, authorization_sha, final, *, workflow):
    """Derive recovery inputs from real reaccepted slice states and finding evidence."""
    contract = Path(contract_path)
    value = workflow.contract(str(contract))
    auth = authorization.verify_historical(contract, repo, authorization_path, authorization_sha, workflow=workflow)
    events = workflow.history(contract.parent / repo, value)
    workflow.require(events and str(events[-1][1]) == auth["previous_state_path"]
                     and workflow.guarded_sha(events[-1][1], value) == auth["previous_state_sha256"],
                     "Repo review state changed during slice recovery")
    review = workflow.guarded_load(auth["review_path"], value)
    route = authorization.routing.verify_historical(contract, repo, auth["routing_path"], auth["routing_sha256"],
                                                     workflow=workflow)
    all_findings = {item["id"]: item for item in review["findings"]}
    gathered, slices = {}, {}
    final_refresh_record = None
    for identifier in auth["execution_order"]:
        history = workflow.history(contract.parent / repo / "slices" / identifier, value)
        original = auth["starting_slices"][identifier]
        workflow.require(history and history[-1][2].get("status") == "accepted"
                         and workflow.guarded_sha(history[-1][1], value) != original["state_sha256"],
                         "Slice has not completed its integration recheck: " + identifier)
        workflow.audit_slice_history(str(contract), repo, identifier, strict=True)
        checkpoint_path = (workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "review-checkpoints" /
                           auth["previous_state_sha256"] / (identifier + ".json"))
        checkpoint = workflow.guarded_load(checkpoint_path, value)
        checkpoint_sha = workflow.guarded_sha(checkpoint_path, value)
        workflow.require(checkpoint.get("authorization_path") == str(authorization_path)
                         and checkpoint.get("authorization_sha256") == authorization_sha
                         and checkpoint.get("previous_state_path") == original["state_path"]
                         and checkpoint.get("previous_state_sha256") == original["state_sha256"],
                         "Slice recovery checkpoint differs from its authorization")
        suffix = [event for _, _, event in history if event.get("integration_path") == str(checkpoint_path)]
        workflow.require(suffix and suffix[-1] == history[-1][2], "Slice acceptance does not retain its checkpoint")
        slices[identifier] = {"previous_state": {"path": original["state_path"], "sha256": original["state_sha256"]},
                              "checkpoint": {"path": str(checkpoint_path), "sha256": checkpoint_sha},
                              "accepted_state": reference(history[-1][1], value, workflow=workflow)}
        if identifier in auth["edit_paths"]:
            edits = [event for event in suffix if event.get("status") == "edited-unverified"
                     and event.get("action") == "integration-fix"]
            workflow.require(len(edits) == 1 and isinstance(edits[0].get("slice_repo_repair_applied_path"), str),
                             "Slice repair has no observed findings handoff")
            refreshed = [event for event in suffix if event.get("status") == "edited-unverified"
                         and event.get("action") == "review-fix" and event.get("repo_finding_refresh_applied_path")]
            applied_path = (refreshed[-1]["repo_finding_refresh_applied_path"] if refreshed
                            else edits[0]["slice_repo_repair_applied_path"])
            record = workflow.guarded_load(applied_path, value)
            workflow.state.applied(record, review)
            assigned = {key for key, owners in auth["finding_slices"].items() if identifier in owners}
            refresh_task_path = refreshed[-1].get("repo_finding_refresh_task_path") if refreshed else None
            all_refresh = (isinstance(refresh_task_path, str) and
                           workflow.guarded_load(refresh_task_path, value).get("repo_refresh_followup_all") is True)
            expected = set(auth["finding_slices"]) if all_refresh else assigned
            workflow.require({item["id"] for item in record["applied"]} == expected and not record["failed"],
                             "Slice repair findings differ from their assignment")
            for item in record["applied"]:
                workflow.require(item.get("verification_kind") == all_findings[item["id"]]["verification_kind"]
                                 and item.get("evidence_paths"), "Slice repair finding evidence is missing")
                if item["id"] in assigned:
                    gathered.setdefault(item["id"], []).append(item)
            for event in suffix:
                path = (event.get("repo_final_refresh_applied_path") if event.get("status") == "edited-unverified"
                        and event.get("action") == "integration-fix" else None)
                if path:
                    workflow.require(final_refresh_record is None, "Multiple final repo finding refreshes")
                    final_refresh_record = (identifier, path)
            if all_refresh:
                workflow.require(final_refresh_record is not None and final_refresh_record[0] == identifier,
                                 "Final follow-up has no prior multi-author verification")
                final_refresh_record = (identifier, applied_path)
    fresh_by_id = None
    if final_refresh_record is not None:
        identifier, path = final_refresh_record
        finding_proofs.validate(value, repo, identifier, auth, path, final, workflow=workflow, final_refresh=True)
        fresh = workflow.guarded_load(path, value)
        fresh_by_id = {item["id"]: item for item in fresh["applied"]}
    applied, skipped = [], []
    for row in route["findings"]:
        identifier = row["id"]
        if row["action"] == "deferred":
            skipped.append({"id": identifier, "reason": "Previously deferred by the user"})
            continue
        items = gathered.get(identifier, [])
        workflow.require(len(items) == len(auth["finding_slices"][identifier]), "A finding owner did not submit evidence")
        selected = [fresh_by_id[identifier]] if fresh_by_id is not None else items
        for item in selected:
            for proof in item["evidence_paths"]:
                workflow.finding_proof(value, repo, proof, final, identifier, item["verification_kind"])
        applied.append({"id": identifier, "verification_kind": all_findings[identifier]["verification_kind"],
                        "verified": "; ".join(item["verified"] for item in selected),
                        "evidence_paths": list(dict.fromkeys(path for item in selected for path in item["evidence_paths"]))})
    result = {"schema_version": workflow.VERSION, "run_id": value["run_id"], "repo": repo, "round": review["round"],
              "applied": applied, "failed": [], "skipped": skipped}
    workflow.state.applied(result, review)
    return {"authorization": auth, "slices": slices, "applied": result,
            "finding_slices": auth["finding_slices"]}


def advance(project_root, contract_path, repo, authorization_path, authorization_sha, *, workflow, journal, helper):
    """Publish the repaired gate and charge one repo pass using observed evidence."""
    project, contract = Path(project_root), Path(contract_path)
    value = workflow.contract(str(contract))
    auth = authorization.verify_historical(contract, repo, authorization_path, authorization_sha, workflow=workflow)
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
    deadline = journal.autonomous_deadline(str(contract))
    with ExitStack() as stack:
        for descriptor in journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None):
            stack.callback(os.close, descriptor)
        events = workflow.history(contract.parent / repo, value)
        if events and events[-1][2].get("status") == "edited-unverified" and events[-1][2].get("slice_repair_recovery_path"):
            state_path, completed = events[-1][1:]
            recovery_path = completed["slice_repair_recovery_path"]
            record = workflow.guarded_load(recovery_path, value)
            workflow.require(record.get("previous_state") == {"path": auth["previous_state_path"],
                              "sha256": auth["previous_state_sha256"]}
                             and record.get("finding_slices") == auth["finding_slices"],
                             "Existing repo recovery belongs to another review")
            workflow.validate_history(str(contract), repo)
            scope = sorted(set(completed.get("scope", [])) | set(completed.get("source_scope", [])))
            workflow.fresh(value, repo, completed["source_manifest"], scope, completed.get("excludes", []))
            return {"status": "edited-unverified", "state_path": str(state_path), "recovery_path": recovery_path}
        workflow.require(events and str(events[-1][1]) == auth["previous_state_path"], "Repo review state changed")
        reserved = reservation.pending(contract, repo, workflow=workflow)
        workflow.require(reserved and reserved["record"]["authorization_path"] == str(authorization_path)
                         and reserved["record"]["authorization_sha256"] == authorization_sha,
                         "Slice repo recovery has no matching budget reservation")
        previous = events[-1][2]
        histories = {identifier: workflow.history(contract.parent / repo / "slices" / identifier, value)
                     for identifier in auth["starting_slices"]}
        workflow.require(all(rows and rows[-1][2].get("status") == "accepted" for rows in histories.values()),
                         "All slice repairs must be accepted before repository recovery")
        touched = {path for rows in histories.values() for path in rows[-1][2]["touched"]}
        scope = sorted(touched | set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
        captured = workflow.state.capture(value["repo_paths"][repo], scope, previous.get("excludes", []),
                                          workflow.repo_read_excludes(value, repo), policies=workflow.read_policy(value))
        selected = prepare(contract, repo, authorization_path, authorization_sha, captured, workflow=workflow)
        directory = contract.parent / repo / ("rounds-" + auth["previous_state_sha256"])
        source, gate, applied, recovery, request = (directory / name for name in (
            "source.json", "slice-gate.json", "round-" + str(selected["applied"]["round"]) + "-applied.json",
            "slice-recovery.json", "transition-request.json"))
        expanded_scope = sorted(set(previous.get("scope", [])) | touched)
        scope_path = directory / "scope.json"
        for path in (directory, source, gate, applied, recovery, request, scope_path):
            workflow.guard_path(path, value)
        with workflow.state.open_directory(directory, create=True):
            pass
        def publish(path, record):
            try:
                journal.publish(path, record, policy_contract=str(contract))
            except FileExistsError:
                workflow.require(workflow.guarded_load(path, value) == record, "Existing repo recovery artifact differs")
        publish(source, captured)
        initial = events[0][2]["source_manifest"]
        schedule = value["slice_schedules"][repo]["path"]
        expected_gate = workflow.prepare_slice_gate(str(contract), repo, schedule, initial, str(source))
        publish(gate, expected_gate)
        publish(applied, selected["applied"])
        record = {"schema_version": workflow.VERSION, "run_id": value["run_id"], "repo": repo,
                  "previous_state": reference(events[-1][1], value, workflow=workflow),
                  "review": reference(auth["review_path"], value, workflow=workflow),
                  "slice_gate": reference(gate, value, workflow=workflow),
                  "applied": reference(applied, value, workflow=workflow), "slices": selected["slices"],
                  "finding_slices": selected["finding_slices"]}
        if expanded_scope != previous.get("scope", []):
            publish(scope_path, expanded_scope)
            record["scope"] = reference(scope_path, value, workflow=workflow)
        publish(recovery, record)
        transition = {"status": "edited-unverified", "action": "review-fix", "source_manifest": str(source),
                      "slice_repair_recovery_path": str(recovery)}
        if "scope" in record:
            transition["scope_path"] = str(scope_path)
        publish(request, transition)
        out = contract.parent / repo / ("state-" + str(len(events) + 1) + ".json")
        helper(project, "transition", "--contract", contract, "--repo", repo, "--file", request, "--out", out)
        return {"status": "edited-unverified", "state_path": str(out), "recovery_path": str(recovery)}
