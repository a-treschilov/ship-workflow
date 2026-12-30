"""Repair attributed slice failures and recheck affected accepted slices."""

import importlib.util
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_slice_failed_check_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


review = load("autonomous_review")
workflow, journal = review.workflow, review.journal


def advance(project_root, contract_path, repo, host, executable, *, verify_models=True):
    """Use the recorded order, then settle the same repository repair reservation."""
    project, contract = Path(project_root), Path(contract_path)
    value = workflow.contract(str(contract))
    reserved = load("slice_failed_check_reservation").pending(contract, repo)
    workflow.require(project.is_absolute() and contract.is_absolute() and reserved is not None,
                     "Failed-check repair requires its original reservation")
    auth = reserved["authorization"]
    for identifier in auth["execution_order"]:
        rows = workflow.history(contract.parent / repo / "slices" / identifier, value)
        workflow.require(rows, "Failed-check repair lost an accepted slice")
        workflow.audit_slice_history(str(contract), repo, identifier, strict=True)
        state_path, latest = rows[-1][1:]
        original = auth["starting_slices"][identifier]
        if workflow.guarded_sha(state_path, value) == original["state_sha256"]:
            workflow.require(str(state_path) == original["state_path"] and latest["status"] == "accepted",
                             "Failed-check starting slice changed")
            if identifier in auth["write_scopes"]:
                result = load("slice_failed_check_dispatch").advance(project, contract, repo, identifier, host, executable,
                                                                       verify_models=verify_models)
            else:
                repo_rows = workflow.history(contract.parent / repo, value)
                gate = repo_rows[-1][2].get("slice_gate_reservation") if repo_rows else None
                if (isinstance(gate, dict) and gate.get("slice_id") == identifier
                        and gate.get("slice_state_path") == str(state_path)
                        and gate.get("slice_state_sha256") == original["state_sha256"]):
                    load("slice_dependency_failure").active_checkpoint(contract, value, repo, identifier, state_path,
                                                                         workflow=workflow)
                    result = load("autonomous_slice_gate_repair").advance(project, contract, repo, identifier, host,
                                                                           executable, verify_models=verify_models)
                else:
                    prepared = load("slice_failed_check_checkpoint").publish(contract, repo, identifier)
                    workflow.require(prepared["record"]["mode"] == "dependency-recheck", "Failed-check dependency differs")
                    if any(item.get("kind") == "static" for item in value["pre_review_checks"][repo]):
                        static = load("autonomous_static_checks").before_slice_checks(
                            project, contract, value, repo, identifier, state_path, host, executable,
                            verify_models=verify_models, integration_path=prepared["path"])
                        if static is not None:
                            return {**static, "slice_id": identifier, "stage": "slice-static-dependency-recheck"}
                    result = load("autonomous_slice_checks").advance(project, contract, repo, identifier,
                                                                        integration_path=prepared["path"])
                    if (result.get("status") == "blocked" and result.get("phase_status") == "failed"
                            and result.get("repairable_failures")):
                        result = load("autonomous_slice_gate_repair").advance(project, contract, repo, identifier, host,
                                                                               executable, verify_models=verify_models)
            return {**result, "slice_id": identifier}
        checkpoint_path = latest.get("integration_path")
        workflow.require(isinstance(checkpoint_path, str), "Reopened failed-check slice lacks its checkpoint")
        checkpoint = load("slice_failed_check_checkpoint").verify_historical(
            contract, repo, identifier, checkpoint_path, workflow.guarded_sha(checkpoint_path, value), workflow=workflow)
        workflow.require(checkpoint["authorization_path"] == reserved["reference"]["path"]
                         and checkpoint["authorization_sha256"] == reserved["reference"]["sha256"],
                         "Slice state belongs to another failed-check repair")
        status = latest.get("status")
        if status == "accepted":
            continue
        if status == "edited-unverified":
            repo_rows = workflow.history(contract.parent / repo, value)
            gate = repo_rows[-1][2].get("slice_gate_reservation") if repo_rows else None
            if (isinstance(gate, dict) and gate.get("slice_id") == identifier
                    and gate.get("slice_state_path") == str(state_path)
                    and gate.get("slice_state_sha256") == workflow.guarded_sha(state_path, value)):
                result = load("autonomous_slice_gate_repair").advance(project, contract, repo, identifier, host, executable,
                                                                       verify_models=verify_models)
            else:
                if any(item.get("kind") == "static" for item in value["pre_review_checks"][repo]):
                    static = load("autonomous_static_checks").before_slice_checks(
                        project, contract, value, repo, identifier, state_path, host, executable, verify_models=verify_models)
                    if static is not None:
                        return {**static, "slice_id": identifier, "stage": "slice-static-pre-review"}
                result = load("autonomous_slice_checks").advance(project, contract, repo, identifier)
                if (result.get("status") == "blocked" and result.get("phase_status") == "failed"
                        and result.get("repairable_failures")):
                    result = load("autonomous_slice_gate_repair").advance(project, contract, repo, identifier, host,
                                                                           executable, verify_models=verify_models)
        elif status == "pre-review-passed":
            result = load("autonomous_slice_review").advance(project, contract, repo, identifier, host, executable,
                                                               verify_models=verify_models)
        elif status == "reviewed":
            result = load("autonomous_slice_accept").advance(project, contract, repo, identifier)
        elif status == "needs-fix":
            result = load("autonomous_slice_repair").advance(project, contract, repo, identifier, host, executable,
                                                               verify_models=verify_models)
        else:
            return {"status": "blocked", "slice_id": identifier, "stage": "slice-" + str(status),
                    "reason": "Failed-check repair cannot continue from its current state"}
        return {**result, "slice_id": identifier}
    return load("slice_plan_gap_recovery").advance(project, contract, repo, reserved["reference"]["path"],
        reserved["reference"]["sha256"], workflow=workflow, journal=journal, helper=review.helper, failed_check=True)
