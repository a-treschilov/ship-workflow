"""Advance whole-repo review recovery through the original slice authors."""

import importlib.util
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_slice_repo_repair_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


review = load("autonomous_review")
workflow, journal = review.workflow, review.journal
checkpoint = load("slice_repo_repair_checkpoint")
dispatch = load("slice_repo_repair_dispatch")
checks = load("autonomous_slice_checks")
slice_review = load("autonomous_slice_review")
accept = load("autonomous_slice_accept")
recovery = load("slice_repo_repair_recovery")
reservation = load("slice_repo_repair_reservation")


def advance(project_root, contract_path, repo, host, executable, *, verify_models=True):
    """Advance one audited repair step, preserving the original review and author."""
    project, contract = Path(project_root), Path(contract_path)
    value = workflow.contract(str(contract))
    if (not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json"
            or repo not in value.get("slice_schedules", {}) or value.get("from_review")
            or not value.get("telemetry_policy", {}).get("agent_slice_implementation_required")):
        raise ValueError("Slice repo recovery requires a bound autonomous slice run")
    events = workflow.history(contract.parent / repo, value)
    if not events or events[-1][2].get("status") != "needs-fix":
        raise ValueError("Slice repo recovery requires a current repo review with findings")
    state_sha = workflow.guarded_sha(events[-1][1], value)
    reserved = reservation.reserve(contract, repo, workflow=workflow, journal=journal)
    if reserved["status"] != "reserved":
        return {**reserved, "status": "blocked", "stage": "slice-repo-routing"}
    path = Path(reserved["record"]["authorization_path"])
    digest, auth = reserved["record"]["authorization_sha256"], reserved["authorization"]
    for identifier in auth["execution_order"]:
        history = workflow.history(contract.parent / repo / "slices" / identifier, value)
        workflow.require(history, "Slice repo recovery lost its accepted history")
        workflow.audit_slice_history(str(contract), repo, identifier, strict=True)
        state_path, latest = history[-1][1:]
        original = auth["starting_slices"][identifier]
        current_sha = workflow.guarded_sha(state_path, value)
        if current_sha == original["state_sha256"]:
            workflow.require(str(state_path) == original["state_path"] and latest["status"] == "accepted",
                             "Slice repo recovery original acceptance changed")
            prepared = checkpoint.publish(contract, repo, identifier, workflow=workflow, journal=journal)
            if identifier in auth["edit_paths"]:
                result = dispatch.advance(project, contract, repo, identifier, host, executable, verify_models=verify_models)
            else:
                workflow.require(prepared["status"] == "ready" and prepared["record"]["mode"] == "dependency-recheck",
                                 "Slice dependency recheck is not ready")
                if any(item.get("kind") == "static" for item in value["pre_review_checks"][repo]):
                    static = load("autonomous_static_checks").before_slice_checks(
                        project, contract, value, repo, identifier, state_path, host, executable,
                        verify_models=verify_models, integration_path=prepared["path"])
                    if static is not None:
                        return {**static, "slice_id": identifier, "stage": "slice-static-dependency-recheck"}
                result = checks.advance(project, contract, repo, identifier, integration_path=prepared["path"])
            return {**result, "slice_id": identifier}
        checkpoint_path = (workflow.guarded_resolve(contract.parent.absolute(), value) / repo /
                           "review-checkpoints" / state_sha / (identifier + ".json"))
        workflow.guard_path(checkpoint_path, value)
        saved = workflow.guarded_load(checkpoint_path, value)
        workflow.require(saved.get("authorization_path") == str(path) and saved.get("authorization_sha256") == digest
                         and latest.get("integration_path") == str(checkpoint_path),
                         "Slice state does not belong to the authorized recovery")
        status = latest.get("status")
        if status == "accepted":
            continue
        if status == "edited-unverified":
            if any(item.get("kind") == "static" for item in value["pre_review_checks"][repo]):
                static = load("autonomous_static_checks").before_slice_checks(
                    project, contract, value, repo, identifier, state_path, host, executable, verify_models=verify_models)
                if static is not None:
                    return {**static, "slice_id": identifier, "stage": "slice-static-pre-review"}
            result = checks.advance(project, contract, repo, identifier)
        elif status == "pre-review-passed":
            result = slice_review.advance(project, contract, repo, identifier, host, executable, verify_models=verify_models)
        elif status == "reviewed":
            result = accept.advance(project, contract, repo, identifier)
        elif status == "needs-fix":
            result = load("autonomous_slice_repair").advance(project, contract, repo, identifier, host, executable,
                                                            verify_models=verify_models)
        else:
            return {"status": "blocked", "slice_id": identifier, "stage": "slice-" + str(status),
                    "reason": "Slice recovery cannot continue from its current state"}
        return {**result, "slice_id": identifier}
    return recovery.advance(project, contract, repo, path, digest, workflow=workflow, journal=journal, helper=review.helper)
