"""Bind a final read-only verification of cross-slice repo findings."""

import json
from pathlib import Path


def context(contract_path, value, repo, slice_id, phase_id, checkpoint, checkpoint_path, checkpoint_sha, reserved, *, workflow):
    auth = reserved["authorization"]
    writers = [identifier for identifier in auth["execution_order"] if identifier in auth["edit_paths"]]
    workflow.require(len(writers) > 1 and writers[-1] == slice_id and checkpoint.get("slice_id") == slice_id
                     and checkpoint.get("authorization_path") == reserved["record"]["authorization_path"]
                     and checkpoint.get("authorization_sha256") == reserved["record"]["authorization_sha256"],
                     "Only the final slice author may refresh cross-slice findings")
    contract = Path(contract_path)
    directory = contract.parent / repo / "slices" / slice_id / "repo-review-repair" / phase_id
    result = {"repo": repo, "slice_id": slice_id, "phase_id": phase_id,
              "checkpoint_path": str(checkpoint_path), "checkpoint_sha256": checkpoint_sha,
              "reservation_path": reserved["path"], "reservation_sha256": reserved["sha256"],
              "repo_review_path": auth["review_path"], "repo_review_sha256": auth["review_sha256"],
              "finding_ids": sorted(auth["finding_slices"]),
              "task_path": str(contract.parent / "tasks" / (phase_id + "-repo-final.json")),
              "evidence_dir": str(directory / "repo-final-evidence"), "round_dir": str(directory / "repo-final-round"),
              "source_scope_path": str(directory / "repo-final-scope.json")}
    for key in ("task_path", "evidence_dir", "round_dir", "source_scope_path"):
        workflow.guard_path(result[key], value)
    return result


def prompt_marker(context):
    return "SLICE_REPO_FINAL_REFRESH=" + json.dumps(context, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def applied_path(handoff, context, review_round):
    value = handoff.get("repo_final_applied") if isinstance(handoff, dict) else None
    if (not isinstance(value, str) or "\0" in value or not Path(value).is_absolute() or ".." in Path(value).parts
            or type(review_round) is not int or review_round < 1
            or Path(value) != Path(context["round_dir"]) / ("round-" + str(review_round) + "-applied.json")):
        raise ValueError("Final repo refresh must return its assigned applied artifact")
    return Path(value)
