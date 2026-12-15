"""Advance a checker-identified plan gap through its contributing slice authors."""

import importlib.util
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_slice_plan_gap_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


review = load("autonomous_review")
workflow, journal = review.workflow, review.journal


def advance(project_root, contract_path, repo, host, executable, *, verify_models=True):
    """Repair affected slices in dependency order, then request repository recovery."""
    project, contract = Path(project_root), Path(contract_path)
    value = workflow.contract(str(contract))
    policy = value.get("telemetry_policy", {})
    workflow.require(project.is_absolute() and contract.is_absolute() and contract.name == "contract.json"
                     and repo in value.get("slice_schedules", {}) and not value.get("from_review")
                     and all(policy.get(name) is True for name in
                             ("agent_slice_implementation_required", "agent_checker_required", "agent_plan_gap_required")),
                     "Autonomous slice plan-gap requires the bound author and checker policies")
    events = workflow.history(contract.parent / repo, value)
    workflow.require(events and events[-1][2].get("status") == "gates-passed",
                     "Slice plan-gap requires passed repository gates")
    reserved = load("slice_plan_gap_reservation").pending(contract, repo, workflow=workflow)
    if reserved is None:
        checked = load("autonomous_assessment").advance(project, contract, repo, host, executable, verify_models=verify_models)
        if checked.get("status") != "blocked" or not checked.get("assessment_path") or not checked.get("criterion_ids"):
            return checked
        outcome = load("slice_plan_gap_reservation").reserve(contract, repo, checked["assessment_path"],
                                                               workflow=workflow, journal=journal)
        if outcome.get("status") != "reserved":
            return outcome
        reserved = outcome
    auth = reserved["authorization"]
    for identifier in auth["execution_order"]:
        rows = workflow.history(contract.parent / repo / "slices" / identifier, value)
        workflow.require(rows, "Plan-gap recovery lost an accepted slice")
        workflow.audit_slice_history(str(contract), repo, identifier, strict=True)
        state_path, latest = rows[-1][1:]
        original = auth["starting_slices"][identifier]
        digest = workflow.guarded_sha(state_path, value)
        if digest == original["state_sha256"]:
            workflow.require(str(state_path) == original["state_path"] and latest["status"] == "accepted",
                             "Plan-gap starting slice changed")
            if identifier in auth["write_scopes"]:
                result = load("slice_plan_gap_dispatch").advance(project, contract, repo, identifier, host, executable,
                                                                   verify_models=verify_models)
            else:
                repo_rows = workflow.history(contract.parent / repo, value)
                gate = repo_rows[-1][2].get("slice_gate_reservation") if repo_rows else None
                gate_reserved = (isinstance(gate, dict) and gate.get("slice_id") == identifier
                                 and gate.get("slice_state_path") == str(state_path)
                                 and gate.get("slice_state_sha256") == digest)
                if gate_reserved:
                    result = load("autonomous_slice_gate_repair").advance(project, contract, repo, identifier, host, executable,
                                                                          verify_models=verify_models)
                else:
                    prepared = load("slice_plan_gap_checkpoint").publish(contract, repo, identifier, workflow=workflow, journal=journal)
                    workflow.require(prepared["record"]["mode"] == "dependency-recheck", "Plan-gap dependency checkpoint differs")
                    if any(item.get("kind") == "static" for item in value["pre_review_checks"][repo]):
                        static = load("autonomous_static_checks").before_slice_checks(
                            project, contract, value, repo, identifier, state_path, host, executable,
                            verify_models=verify_models, integration_path=prepared["path"])
                        if static is not None:
                            return {**static, "slice_id": identifier, "stage": "slice-static-dependency-recheck"}
                    result = load("autonomous_slice_checks").advance(project, contract, repo, identifier,
                                                                        integration_path=prepared["path"])
                    if result.get("status") == "blocked" and result.get("repairable_failures"):
                        result = load("autonomous_slice_gate_repair").advance(project, contract, repo, identifier, host,
                                                                              executable, verify_models=verify_models)
            return {**result, "slice_id": identifier}
        checkpoint_path = latest.get("integration_path")
        workflow.require(isinstance(checkpoint_path, str), "Reopened plan-gap slice lacks its checkpoint")
        checkpoint_sha = workflow.guarded_sha(checkpoint_path, value)
        checkpoint = load("slice_plan_gap_checkpoint").verify_historical(contract, repo, identifier, checkpoint_path,
                                                                          checkpoint_sha, workflow=workflow)
        workflow.require(checkpoint["authorization_path"] == reserved["record"]["authorization_path"]
                         and checkpoint["authorization_sha256"] == reserved["record"]["authorization_sha256"],
                         "Slice state belongs to another plan-gap recovery")
        status = latest.get("status")
        if status == "accepted":
            continue
        if status == "edited-unverified":
            repo_rows = workflow.history(contract.parent / repo, value)
            gate = repo_rows[-1][2].get("slice_gate_reservation") if repo_rows else None
            gate_reserved = (isinstance(gate, dict) and gate.get("slice_id") == identifier
                             and gate.get("slice_state_path") == str(state_path)
                             and gate.get("slice_state_sha256") == digest)
            if gate_reserved:
                result = load("autonomous_slice_gate_repair").advance(project, contract, repo, identifier, host, executable,
                                                                      verify_models=verify_models)
            else:
                if any(item.get("kind") == "static" for item in value["pre_review_checks"][repo]):
                    static = load("autonomous_static_checks").before_slice_checks(
                        project, contract, value, repo, identifier, state_path, host, executable, verify_models=verify_models)
                    if static is not None:
                        return {**static, "slice_id": identifier, "stage": "slice-static-pre-review"}
                result = load("autonomous_slice_checks").advance(project, contract, repo, identifier)
                if result.get("status") == "blocked" and result.get("repairable_failures"):
                    result = load("autonomous_slice_gate_repair").advance(project, contract, repo, identifier, host, executable,
                                                                          verify_models=verify_models)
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
                    "reason": "Slice plan-gap recovery cannot continue from its current state"}
        return {**result, "slice_id": identifier}
    return load("slice_plan_gap_recovery").advance(project, contract, repo, reserved["record"]["authorization_path"],
        reserved["record"]["authorization_sha256"], workflow=workflow, journal=journal, helper=review.helper)
