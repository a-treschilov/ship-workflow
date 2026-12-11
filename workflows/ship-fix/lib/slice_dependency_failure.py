"""Bind a failed dependency recheck to its original plan-gap checkpoint."""

from pathlib import Path


def active_checkpoint(contract_path, value, repo, slice_id, state_path, *, workflow):
    """Find only a recheck explicitly authorized for the current accepted slice."""
    contract, state_path = Path(contract_path), Path(state_path)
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
