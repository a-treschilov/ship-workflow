"""Describe and validate the handoff from an operation-bound slice repair."""

import importlib.util
import json
from pathlib import Path


spec = importlib.util.spec_from_file_location("ship_slice_repair_result_common",
                                               Path(__file__).with_name("agent_repair_result.py"))
common = importlib.util.module_from_spec(spec)
spec.loader.exec_module(common)
decode = common.decode


def checkpoint(identifier, author, applied, draft, task, matrix=None, *, hash_file, repo_applied=None):
    result = common.checkpoint(identifier, author, applied, draft, task, matrix, hash_file=hash_file)
    if repo_applied is not None:
        result.update(repo_applied_path=str(repo_applied), repo_applied_sha256=hash_file(repo_applied))
    return result


def bound_prompt(value, repo, slice_id, previous_path, previous, task_path, schedule_sha256):
    context = {"repo": repo, "repo_path": value["repo_paths"][repo], "slice_id": slice_id,
               "state_path": str(previous_path), "source_manifest": previous["source_manifest"],
               "review_path": previous["review_path"], "round": previous["latest_review_round"],
               "author_agent_id": previous["author_agent_id"], "task_path": str(task_path),
               "schedule_sha256": schedule_sha256}
    return "Bound slice review repair inputs (JSON):\n" + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n\n"


def handoff_paths(handoff, evidence_dir, round_dir, round_number):
    """Classify paths lexically before any file access or dereferencing."""
    if not isinstance(handoff, dict):
        raise ValueError("Invalid slice repair handoff")
    evidence, rounds = Path(evidence_dir), Path(round_dir)
    if not evidence.is_absolute() or not rounds.is_absolute() or type(round_number) is not int or round_number < 1:
        raise ValueError("Invalid slice repair artifact roots")
    values = [handoff.get("applied"), handoff.get("capsule")]
    if handoff.get("matrix") is not None:
        values.append(handoff["matrix"])
    if any(not isinstance(item, str) or "\0" in item or not Path(item).is_absolute()
           or ".." in Path(item).parts for item in values):
        raise ValueError("Slice repair handoff must use safe absolute paths")
    applied, draft = map(Path, values[:2])
    matrix = Path(values[2]) if len(values) == 3 else None
    if (applied != rounds / ("round-" + str(round_number) + "-applied.json")
            or not draft.is_relative_to(evidence) or draft == evidence
            or (matrix is not None and (matrix.parent != evidence / "matrix" or matrix.suffix != ".json"))):
        raise ValueError("Slice repair handoff must stay within its assigned artifact directories")
    return applied, draft, matrix
