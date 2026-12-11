"""Bind fresh repo-finding evidence to a later slice review repair."""

import json
from pathlib import Path


def context(contract_path, value, repo, slice_id, previous, phase_id, *, workflow, reservation, refresh_all=False):
    contract = Path(contract_path)
    checkpoint_path = previous.get("integration_path")
    workflow.require(isinstance(checkpoint_path, str), "Slice follow-up lacks its integration checkpoint")
    workflow.guard_path(checkpoint_path, value)
    checkpoint = workflow.guarded_load(checkpoint_path, value)
    workflow.require(checkpoint.get("slice_id") == slice_id
                     and checkpoint.get("authorization_path") == reservation["record"]["authorization_path"]
                     and checkpoint.get("authorization_sha256") == reservation["record"]["authorization_sha256"],
                     "Slice follow-up differs from the reserved integration")
    auth = reservation["authorization"]
    assigned = sorted(identifier for identifier, owners in auth["finding_slices"].items() if slice_id in owners)
    workflow.require(assigned, "Slice follow-up has no assigned repo finding")
    writers = [identifier for identifier in auth["execution_order"] if identifier in auth["edit_paths"]]
    workflow.require(not refresh_all or (len(writers) > 1 and writers[-1] == slice_id),
                     "Only the final writer may refresh all repo findings")
    directory = contract.parent / repo / "slices" / slice_id / "repair" / phase_id
    result = {"repo": repo, "slice_id": slice_id, "phase_id": phase_id,
              "checkpoint_path": checkpoint_path, "checkpoint_sha256": workflow.guarded_sha(checkpoint_path, value),
              "reservation_path": reservation["path"], "reservation_sha256": reservation["sha256"],
              "repo_review_path": auth["review_path"], "repo_review_sha256": auth["review_sha256"],
              "finding_ids": sorted(auth["finding_slices"]) if refresh_all else assigned,
              "task_path": str(contract.parent / "tasks" / (phase_id + "-repo-refresh.json")),
              "evidence_dir": str(directory / "repo-refresh-evidence"), "round_dir": str(directory / "repo-refresh-round"),
              "source_scope_path": str(directory / "repo-refresh-scope.json")}
    if refresh_all:
        result["refresh_all"] = True
    for key in ("task_path", "evidence_dir", "round_dir", "source_scope_path"):
        workflow.guard_path(result[key], value)
    return result


def prompt_marker(context):
    return "SLICE_REPO_FINDING_REFRESH=" + json.dumps(context, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def applied_path(handoff, context, review_round):
    value = handoff.get("repo_applied") if isinstance(handoff, dict) else None
    if (not isinstance(value, str) or "\0" in value or not Path(value).is_absolute() or ".." in Path(value).parts
            or type(review_round) is not int or review_round < 1
            or Path(value) != Path(context["round_dir"]) / ("round-" + str(review_round) + "-applied.json")):
        raise ValueError("Repo finding refresh must return its assigned applied artifact")
    return Path(value)
