"""Validate and normalize the JSON returned by a read-only reviewer."""

import copy
import json
from pathlib import Path
import re


def bound_prompt_prefix(value, repo, slice_id, previous_path, previous):
    context = {"repo": repo, "repo_path": value["repo_paths"][repo], "slice_id": slice_id,
               "state_path": str(previous_path), "source_manifest": previous["source_manifest"]}
    return "Bound review inputs (JSON):\n" + json.dumps(context, sort_keys=True, ensure_ascii=True) + "\n\n"


def decode(text):
    text = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", text, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        return envelope(json.loads(fenced.group(1)))
    try:
        return envelope(json.loads(text))
    except json.JSONDecodeError:
        decoder = json.JSONDecoder()
        envelopes, reviews = [], []
        position = 0
        while (position := text.find("{", position)) >= 0:
            try:
                candidate, _ = decoder.raw_decode(text, position)
            except json.JSONDecodeError:
                position += 1
                continue
            if isinstance(candidate, dict) and "review" in candidate and set(candidate) <= {"review", "static_evidence"}:
                envelopes.append(candidate)
            elif isinstance(candidate, dict) and {"coverage", "findings"} <= set(candidate):
                reviews.append(candidate)
            position += 1
        matches = envelopes if envelopes else reviews
        if len(matches) != 1:
            raise ValueError("Reviewer response must contain one JSON review envelope")
        return envelope(matches[0])


def envelope(value):
    if isinstance(value, dict) and "review" in value and set(value) <= {"review", "static_evidence"}:
        return {"review": value["review"], "static_evidence": value.get("static_evidence", [])}
    if isinstance(value, dict) and {"coverage", "findings"} <= set(value):
        return {"review": value, "static_evidence": []}
    raise ValueError("Reviewer response requires review and static_evidence")


def bindings(value, repo, start, end, previous_path, previous_sha256, previous, final, contract_sha256, *, state,
             read_excludes):
    for boundary in (start, end):
        source = boundary.get("review_source")
        if (boundary.get("review_source_policy") != "bound"
                or boundary.get("previous_state_path") != str(previous_path)
                or boundary.get("previous_state_sha256") != previous_sha256
                or not isinstance(source, dict) or source.get("state_sha256") != previous_sha256
                or source.get("contract_sha256") != contract_sha256 or not isinstance(source.get("manifest"), dict)):
            raise ValueError("Reviewer source observation does not bind the current state")
        state.match_source(source["manifest"], final, read_excludes)
    if not (state.timestamp(previous["at"]) <= state.timestamp(start["at"])
            <= state.timestamp(start["review_source"]["observed_at"])
            <= state.timestamp(end["at"]) <= state.timestamp(end["review_source"]["observed_at"])):
        raise ValueError("Reviewer source observation times are inconsistent")
    return {"schema_version": 2, "run_id": value["run_id"], "repo": repo,
            "round": previous.get("latest_review_round", 0) + 1, "source_fingerprint": final["fingerprint"]}


def normalize(envelope, output_dir, phase_id, bindings):
    if (not isinstance(envelope, dict) or set(envelope) != {"review", "static_evidence"}
            or not isinstance(envelope["review"], dict) or not isinstance(envelope["static_evidence"], list)):
        raise ValueError("Reviewer response requires review and static_evidence")
    review = copy.deepcopy(envelope["review"])
    if "agent_review_phase_id" in review:
        raise ValueError("Reviewer cannot supply its own phase binding")
    if (not isinstance(bindings, dict)
            or set(bindings) != {"schema_version", "run_id", "repo", "round", "source_fingerprint"}):
        raise ValueError("Invalid reviewer lifecycle bindings")
    review.update(bindings)
    dispositions = review.get("dispositions", [])
    if not isinstance(dispositions, list) or not all(isinstance(item, dict) for item in dispositions):
        raise ValueError("Reviewer dispositions must be objects")
    referenced = set()
    for item in dispositions:
        if not isinstance(item.get("id"), str) or not item["id"].strip():
            raise ValueError("Reviewer disposition needs a finding ID")
        paths = item.get("evidence_paths", [])
        if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
            raise ValueError("Reviewer disposition evidence paths must be strings")
        referenced.update(path.removeprefix("evidence:") for path in paths if path.startswith("evidence:"))
    identifiers = []
    closed = {item.get("id") for item in dispositions}
    for entry in envelope["static_evidence"]:
        if not isinstance(entry, dict) or set(entry) != {"id", "finding_id", "assertion", "sites", "environment", "data_scope"}:
            raise ValueError("Invalid reviewer static observation")
        identifier = entry["id"]
        if (not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier)
                or identifier in identifiers
                or any(not isinstance(entry[key], str) or not entry[key].strip()
                       for key in ("finding_id", "assertion", "environment", "data_scope"))
                or entry["finding_id"] not in closed
                or not isinstance(entry["sites"], list) or not entry["sites"]
                or any(not isinstance(site, str) or not site.strip() for site in entry["sites"])):
            raise ValueError("Invalid reviewer static observation fields")
        identifiers.append(identifier)
    if set(identifiers) != referenced:
        raise ValueError("Reviewer static observations and references differ")
    for item in dispositions:
        item["evidence_paths"] = [str(Path(output_dir) / ("evidence-" + path.removeprefix("evidence:") + ".json"))
                                  if path.startswith("evidence:") else path for path in item.get("evidence_paths", [])]
    review["agent_review_phase_id"] = phase_id
    return review


def evidence_record(entry, manifest_path, output_dir):
    inspection = Path(output_dir) / ("inspection-" + entry["id"] + ".json")
    return {"kind": "static", "producer": "reviewer", "status": "passed", "assertion": entry["assertion"],
            "environment": entry["environment"], "data_scope": entry["data_scope"],
            "claims": [{"id": entry["finding_id"], "assertion": entry["assertion"]}],
            "before_manifest": manifest_path, "after_manifest": manifest_path, "artifact_paths": [str(inspection)]}
