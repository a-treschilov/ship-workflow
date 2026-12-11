"""Bind and decode a completed repository review-repair handoff."""

import importlib.util
import json
from pathlib import Path


_spec = importlib.util.spec_from_file_location("ship_repair_implementation_result",
                                                Path(__file__).with_name("agent_implementation_result.py"))
implementation = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(implementation)


def bound_prompt(value, repo, previous_path, previous, task_path, capsule_path):
    context = {"repo": repo, "repo_path": value["repo_paths"][repo], "state_path": str(previous_path),
               "source_manifest": previous["source_manifest"], "review_path": previous["review_path"],
               "task_path": str(task_path), "capsule_path": str(capsule_path) if capsule_path else None,
               "amendments": implementation.effective_amendments(value, previous)}
    return "Bound review repair inputs (JSON):\n" + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n\n"


def bound_gate_prompt(value, repo, previous_path, previous, task_path, capsule_path, failures):
    context = {"repo": repo, "repo_path": value["repo_paths"][repo], "state_path": str(previous_path),
               "source_manifest": previous["source_manifest"], "task_path": str(task_path),
               "capsule_path": str(capsule_path) if capsule_path else None, "failures": failures,
               "amendments": implementation.effective_amendments(value, previous)}
    return "Bound gate repair inputs (JSON):\n" + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n\n"


def bound_gap_prompt(value, repo, previous_path, previous, task_path, capsule_path, assessment_path, criterion_ids):
    context = {"repo": repo, "repo_path": value["repo_paths"][repo], "state_path": str(previous_path),
               "source_manifest": previous["source_manifest"], "task_path": str(task_path),
               "capsule_path": str(capsule_path) if capsule_path else None, "assessment_path": str(assessment_path),
               "criterion_ids": criterion_ids, "amendments": implementation.effective_amendments(value, previous)}
    return "Bound plan-gap repair inputs (JSON):\n" + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n\n"


def decode(text):
    value = implementation.decode_object(text)
    if value["status"] == "done":
        for field in ("applied", "capsule"):
            if not isinstance(value.get(field), str) or not Path(value[field]).is_absolute():
                raise ValueError("Successful review repair requires absolute applied and capsule draft paths")
        if "matrix" in value and (not isinstance(value["matrix"], str) or not Path(value["matrix"]).is_absolute()):
            raise ValueError("Repair matrix path must be absolute")
    return value


def checkpoint(identifier, author, applied, draft, task, matrix=None, *, hash_file):
    result = {"schema_version": 1, "phase_id": identifier, "agent_id": author,
              "applied_path": str(applied), "applied_sha256": hash_file(applied),
              "capsule_draft_path": str(draft), "capsule_draft_sha256": hash_file(draft),
              "artifact_task_path": str(task), "artifact_task_sha256": hash_file(task)}
    if matrix is not None:
        result.update(matrix_path=str(matrix), matrix_sha256=hash_file(matrix))
    return result


def decode_gate(text):
    value = implementation.decode_object(text)
    if value["status"] == "done":
        if not isinstance(value.get("capsule"), str) or not Path(value["capsule"]).is_absolute():
            raise ValueError("Successful gate repair requires an absolute capsule draft path")
        if "matrix" in value and (not isinstance(value["matrix"], str) or not Path(value["matrix"]).is_absolute()):
            raise ValueError("Gate repair matrix path must be absolute")
    return value


def gate_checkpoint(identifier, author, draft, task, matrix=None, *, hash_file):
    result = {"schema_version": 1, "phase_id": identifier, "agent_id": author,
              "capsule_draft_path": str(draft), "capsule_draft_sha256": hash_file(draft),
              "artifact_task_path": str(task), "artifact_task_sha256": hash_file(task)}
    if matrix is not None:
        result.update(matrix_path=str(matrix), matrix_sha256=hash_file(matrix))
    return result
