"""Bind a failed dependency recheck to its original integration checkpoint."""

from pathlib import Path


def active_checkpoint(contract_path, value, repo, slice_id, state_path, *, workflow):
    """Find only a recheck explicitly authorized for the current accepted slice."""
    contract, state_path = Path(contract_path), Path(state_path)
    # The failed-check verifier does not yet support inherited read restrictions.
    # Keep its imports out of that path and retain the existing plan-gap behavior.
    policies, _ = workflow.helper_contract_binding(str(contract), workflow.read_policy(value),
                                                    value.get("_expected_contract_sha256"))
    if not policies:
        failed = workflow.pending_slice_failed_check(str(contract), repo)
        if failed is not None:
            return failed_check_checkpoint(contract, value, repo, slice_id, state_path, failed, workflow=workflow)
    reserved = workflow.pending_slice_plan_gap(str(contract), repo)
    workflow.require(reserved is not None, "Dependency failure requires a reserved plan gap")
    auth = reserved["authorization"]
    workflow.require(slice_id in auth["recertify_slices"] and slice_id not in auth["write_scopes"],
                     "Slice is not an authorized dependency recheck")
    rows = workflow.history(contract.parent / repo / "slices" / slice_id, value)
    original = auth["starting_slices"][slice_id]
    workflow.require(rows and rows[-1][1] == state_path and rows[-1][2].get("status") == "accepted"
                     and str(state_path) == original["state_path"]
                     and workflow.guarded_sha(state_path, value) == original["state_sha256"],
                     "Dependency recheck no longer binds the original accepted slice")
    path = (workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "plan-gap-checkpoints" /
            auth["previous_state_sha256"] / (slice_id + ".json"))
    workflow.guard_path(path, value)
    digest = workflow.guarded_sha(path, value)
    checkpoint = workflow.verify_slice_plan_gap_checkpoint(str(contract), repo, slice_id, str(path), digest)
    workflow.require(checkpoint.get("mode") == "dependency-recheck"
                     and checkpoint.get("previous_state_path") == str(state_path)
                     and checkpoint.get("previous_state_sha256") == original["state_sha256"]
                     and checkpoint.get("authorization_path") == reserved["record"]["authorization_path"]
                     and checkpoint.get("authorization_sha256") == reserved["record"]["authorization_sha256"],
                     "Dependency failure checkpoint differs from its authority")
    return {"path": str(path), "sha256": digest, "record": checkpoint}


def failed_check_checkpoint(contract, value, repo, slice_id, state_path, reserved, *, workflow):
    """Bind the dependency to the current reservation and its original author."""
    auth = reserved["authorization"]
    workflow.require(auth.get("kind") == "autonomous-slice-failed-check-v2"
                     and slice_id in auth["recertify_slices"] and slice_id in auth["execution_order"]
                     and slice_id not in auth["write_scopes"], "Slice is not an authorized dependency recheck")
    original = auth["starting_slices"][slice_id]
    rows = workflow.history(contract.parent / repo / "slices" / slice_id, value)
    workflow.require(rows and rows[-1][1] == state_path and rows[-1][2].get("status") == "accepted"
                     and rows[-1][2].get("author_agent_id") == original["author_agent_id"]
                     and str(state_path) == original["state_path"]
                     and workflow.guarded_sha(state_path, value) == original["state_sha256"],
                     "Dependency recheck no longer binds the original accepted slice")
    path = (workflow.guarded_resolve(contract.parent.absolute(), value) / repo / "failed-check-checkpoints" /
            auth["previous_state_sha256"] / (slice_id + ".json"))
    workflow.guard_path(path, value)
    digest = workflow.guarded_sha(path, value)
    repo_rows = workflow.history(contract.parent / repo, value)
    gate = repo_rows[-1][2].get("slice_gate_reservation") if repo_rows else None
    rejoin = (isinstance(gate, dict) and gate.get("slice_id") == slice_id
              and gate.get("slice_state_path") == str(state_path)
              and gate.get("slice_state_sha256") == original["state_sha256"])
    if rejoin:
        checks = workflow._load_internal("autonomous_slice_checks")
        failure = workflow._load_internal("slice_gate_failure").verify_historical(
            contract, value, repo, slice_id, gate["path"], gate["sha256"], state_path,
            workflow=workflow, checks=checks)
        workflow.require(failure.get("dependency_checkpoint") == {"path": str(path), "sha256": digest},
                         "Slice gate reservation belongs to another dependency checkpoint")
        checkpoint = workflow.verify_failed_check_checkpoint(str(contract), repo, slice_id, str(path), digest)
    else:
        checkpoint = workflow._load_internal("slice_failed_check_checkpoint").verify_current(
            str(contract), repo, slice_id, str(path), digest)
    workflow.require(checkpoint.get("mode") == "dependency-recheck"
                     and checkpoint.get("previous_state_path") == str(state_path)
                     and checkpoint.get("previous_state_sha256") == original["state_sha256"]
                     and checkpoint.get("authorization_path") == reserved["reference"]["path"]
                     and checkpoint.get("authorization_sha256") == reserved["reference"]["sha256"]
                     and checkpoint.get("reservation_path") == reserved["path"]
                     and checkpoint.get("reservation_sha256") == reserved["sha256"],
                     "Dependency failure checkpoint differs from its authority")
    return {"path": str(path), "sha256": digest, "record": checkpoint}
