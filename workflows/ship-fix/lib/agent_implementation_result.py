"""Decode an implementer's bounded handoff without inventing agent output."""

import json
from datetime import datetime
from pathlib import Path
import re


def validate_run_metadata(metadata, value, *, require, timestamp):
    require(isinstance(metadata, dict) and metadata.get("schema_version") == 2
            and metadata.get("run_id") == value["run_id"] and metadata.get("workflow") == value["workflow"]
            and metadata.get("repos") == value["repos"], "Run metadata does not match the contract")
    require(isinstance(metadata.get("description"), str) and metadata["description"].strip(),
            "Run metadata needs the original task description")
    if value["workflow"] == "ship":
        require(metadata.get("plan_path") == value.get("plan_path"), "Run metadata plan does not match the contract")
    return timestamp(metadata.get("started_at"))


def effective_amendments(value, previous):
    prior_seals = previous.get("artifact_hashes", {})
    ship = [item for item in value.get("_amendments", []) if prior_seals.get(item.get("path")) == item.get("sha256")]
    cutoff = datetime.fromisoformat(previous["at"].replace("Z", "+00:00"))
    fix = [item for item in value.get("_fix_amendments", [])
           if datetime.fromisoformat(item["at"].replace("Z", "+00:00")) <= cutoff]
    return [{"path": item["path"], "sha256": item["sha256"]} for item in (*ship, *fix)]


def bound_prompt(value, repo, previous_path, previous, task_path, run_metadata_sha256):
    context = {"repo": repo, "repo_path": value["repo_paths"][repo], "state_path": str(previous_path),
               "source_manifest": previous["source_manifest"], "task_path": str(task_path),
               "run_metadata_sha256": run_metadata_sha256, "amendments": effective_amendments(value, previous)}
    return "Bound implementation inputs (JSON):\n" + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n\n"


def checkpoint(identifier, author, matrix, draft, task, *, hash_file):
    return {"schema_version": 1, "phase_id": identifier, "agent_id": author,
            "matrix_path": str(matrix), "matrix_sha256": hash_file(matrix),
            "capsule_draft_path": str(draft), "capsule_draft_sha256": hash_file(draft),
            "artifact_task_path": str(task), "artifact_task_sha256": hash_file(task)}


def valid_handoff_paths(handoff, evidence):
    """Check lexical task boundaries without opening an untrusted author path."""
    evidence = Path(evidence)
    matrix, capsule = Path(handoff["matrix"]), Path(handoff["capsule"])
    return ("\x00" not in str(matrix) and "\x00" not in str(capsule)
            and matrix.parent == evidence / "matrix" and matrix.suffix == ".json"
            and capsule.is_relative_to(evidence) and capsule != evidence and ".." not in capsule.parts)


def decode_object(text):
    if not isinstance(text, str):
        raise ValueError("Implementer response must be text")
    text = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", text, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        text = fenced.group(1)
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        matches, position = [], 0
        while (position := text.find("{", position)) >= 0:
            try:
                candidate, _ = decoder.raw_decode(text, position)
            except json.JSONDecodeError:
                position += 1
                continue
            if isinstance(candidate, dict) and candidate.get("status") in ("done", "blocked", "interrupted"):
                matches.append(candidate)
            position += 1
        if len(matches) != 1:
            raise ValueError("Implementer response must contain one handoff object")
        value = matches[0]
    if not isinstance(value, dict) or value.get("status") not in ("done", "blocked", "interrupted"):
        raise ValueError("Invalid implementer handoff status")
    return value


def decode(text):
    value = decode_object(text)
    if value["status"] == "done":
        for field in ("matrix", "capsule"):
            if not isinstance(value.get(field), str) or not Path(value[field]).is_absolute():
                raise ValueError("Successful implementation requires absolute matrix and capsule draft paths")
    return value
