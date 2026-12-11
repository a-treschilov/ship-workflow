"""Turn an observed slicer recommendation into a bounded schedule candidate.

This module does not publish or approve a contract. The caller must bind the
observed role operation and validate the resulting schedule with the ordinary
workflow validator before publishing it.
"""

import copy
import json
from datetime import datetime


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("Slicer selection requires UTC timestamps")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("Invalid slicer selection timestamp") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Slicer selection timestamp has no timezone")
    return parsed


def decode_result(host, output, repo, *, agent_result):
    """Decode one identified host result and its single attributable proposal."""
    if host == "codex":
        observed = agent_result.codex_result(output)
    elif host == "claude":
        observed = agent_result.claude_result(output)
    else:
        raise ValueError("Unsupported slicer host")
    if observed.get("status") != "completed" or observed.get("permission_denials"):
        raise ValueError("Slicer did not complete without permission denials")
    text = observed.get("result")
    if not isinstance(text, str):
        raise ValueError("Slicer result is missing")
    decoder, position, candidates = json.JSONDecoder(), 0, []
    while (position := text.find("{", position)) >= 0:
        try:
            value, end = decoder.raw_decode(text, position)
        except json.JSONDecodeError:
            position += 1
            continue
        if isinstance(value, dict) and value.get("repo") == repo and "recommendation" in value and "slices" in value:
            candidates.append(("proposed", value))
            position = end
            continue
        elif (isinstance(value, dict) and value.get("status") == "blocked"
              and value.get("repo", repo) == repo and isinstance(value.get("reason"), str) and value["reason"].strip()):
            candidates.append(("blocked", value))
            position = end
            continue
        position += 1
    if len(candidates) != 1:
        raise ValueError("Slicer response must contain one proposal for the requested repository")
    status, candidate = candidates[0]
    if status == "blocked":
        return {"status": status, "reason": candidate["reason"], "session_id": observed["session_id"]}
    return {"status": status, "proposal": candidate, "session_id": observed["session_id"]}


def select(value, repo, proposal, *, authorization, approved_at, operation_end_at):
    """Select a sequential candidate under a prior, explicit user delegation."""
    autonomy = value.get("autonomy") if isinstance(value, dict) else None
    if (not isinstance(autonomy, dict) or autonomy.get("approved_by") != "user"
            or not isinstance(authorization, str) or not authorization.strip()
            or autonomy.get("user_authorization") != authorization
            or timestamp(autonomy.get("approved_at")) > timestamp(operation_end_at)
            or timestamp(operation_end_at) > timestamp(approved_at)):
        raise ValueError("Slicer selection is outside the authorized operation")
    if (repo not in value.get("repos", []) or not isinstance(proposal, dict) or proposal.get("repo") != repo
            or proposal.get("recommendation") not in {"single", "sliced"}
            or not isinstance(proposal.get("reason"), str) or not proposal["reason"].strip()
            or not isinstance(proposal.get("slices"), list) or not proposal["slices"]):
        raise ValueError("Invalid observed slicer recommendation")
    for field in ("unknowns", "risks", "cross_slice_criteria"):
        if not isinstance(proposal.get(field), list) or not all(isinstance(item, str) and item.strip() for item in proposal[field]):
            raise ValueError("Invalid slicer " + field)
    if type(proposal.get("max_parallel")) is not int or not 1 <= proposal["max_parallel"] <= 3:
        raise ValueError("Invalid slicer concurrency recommendation")
    if proposal["recommendation"] == "single":
        if repo in value.get("autonomous_slicing_required", []):
            raise ValueError("The user explicitly required slicing for this repository")
        return {"decision": "unsliced", "schedule": None}
    slices = proposal["slices"]
    if len(slices) < 2 or not all(isinstance(item, dict) for item in slices):
        raise ValueError("Sliced recommendation requires at least two slices")
    identifiers = [item.get("id") for item in slices]
    if any(not isinstance(item, str) or not item for item in identifiers) or len(set(identifiers)) != len(identifiers):
        raise ValueError("Slicer slice IDs must be unique")
    required = {item["id"] for item in value.get("criteria", [])
                if item.get("mandatory") is True and repo in item.get("repos", [])}
    contributions = []
    for item in slices:
        rows = item.get("contributions")
        if (not isinstance(rows, list) or not rows or any(not isinstance(row, dict)
                or not isinstance(row.get("criterion_id"), str) or not row["criterion_id"].strip()
                or not isinstance(row.get("part"), str) or not row["part"].strip() for row in rows)):
            raise ValueError("Every proposed slice needs contributions")
        contributions.extend(row.get("criterion_id") for row in rows)
    if not required <= set(contributions):
        raise ValueError("Slicer recommendation omits a mandatory criterion")
    schedule = {"schema_version": 2, "run_id": value["run_id"], "repo": repo, "approved": True,
                "approved_by": "orchestrator", "approved_at": approved_at, "max_parallel": 1,
                "cross_slice_criteria": copy.deepcopy(proposal["cross_slice_criteria"]), "slices": copy.deepcopy(slices)}
    return {"decision": "sliced", "schedule": schedule}
