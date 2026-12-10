"""Decode and bind a read-only checker's returned acceptance assessment."""

import copy
import json
from pathlib import Path
import re


def bound_prompt_prefix(value, repo, previous_path, previous):
    context = {"repo": repo, "repo_path": value["repo_paths"][repo], "state_path": str(previous_path),
               "source_manifest": previous["source_manifest"]}
    return "Bound assessment inputs (JSON):\n" + json.dumps(context, sort_keys=True, ensure_ascii=True) + "\n\n"


def decode(text):
    if not isinstance(text, str):
        raise ValueError("Checker response must be text")
    text = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", text, flags=re.DOTALL | re.IGNORECASE)
    try:
        result = json.loads(fenced.group(1) if fenced else text)
    except (ValueError, TypeError) as error:
        raise ValueError("Checker response must contain one JSON assessment") from error
    if isinstance(result, dict) and "agent_checker_phase_id" in result:
        raise ValueError("Checker cannot supply its own operation binding")
    if isinstance(result, dict) and result.get("status") in {"blocked", "interrupted", "failed"}:
        if not isinstance(result.get("reason"), str) or not result["reason"].strip():
            raise ValueError("Checker blocker needs a reason")
        return result
    if isinstance(result, dict) and "assessment" in result:
        if set(result) - {"assessment", "static_evidence"} or not isinstance(result["assessment"], dict):
            raise ValueError("Invalid checker assessment envelope")
        entries = result.get("static_evidence", [])
        if not isinstance(entries, list):
            raise ValueError("Checker static evidence must be a list")
        if "agent_checker_phase_id" in result["assessment"]:
            raise ValueError("Checker cannot supply its own operation binding")
        if result["assessment"].get("status") in {"blocked", "interrupted", "failed"}:
            if not isinstance(result["assessment"].get("reason"), str) or not result["assessment"]["reason"].strip():
                raise ValueError("Checker blocker needs a reason")
            return result["assessment"]
        if not isinstance(result["assessment"].get("criteria"), list):
            raise ValueError("Checker response requires an assessment with criteria")
        return {"assessment": result["assessment"], "static_evidence": entries}
    if not isinstance(result, dict) or not isinstance(result.get("criteria"), list):
        raise ValueError("Checker response requires an assessment with criteria")
    return result


def normalize(result, value, repo, phase_id, *, delivery=None, amendments=None):
    entries = result.get("static_evidence", []) if isinstance(result, dict) and "assessment" in result else []
    body = result.get("assessment") if isinstance(result, dict) and "assessment" in result else result
    if (not isinstance(body, dict) or not isinstance(body.get("criteria"), list) or "agent_checker_phase_id" in body
            or body.get("status") in {"blocked", "interrupted", "failed"}
            or not isinstance(entries, list)
            or not isinstance(phase_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", phase_id)):
        raise ValueError("Invalid checker assessment")
    assessment = copy.deepcopy(body)
    identifiers = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"id", "criterion_id", "assertion", "sites", "environment", "data_scope"}:
            raise ValueError("Invalid checker static observation")
        identifier = entry["id"]
        if (not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier) or identifier in identifiers
                or any(not isinstance(entry[key], str) or not entry[key].strip()
                       for key in ("criterion_id", "assertion", "environment", "data_scope"))
                or not isinstance(entry["sites"], list) or not entry["sites"]
                or any(not isinstance(site, str) or not site.strip() for site in entry["sites"])):
            raise ValueError("Invalid checker static observation fields")
        identifiers[identifier] = entry["criterion_id"]
    referenced = set()
    for row in assessment["criteria"]:
        if not isinstance(row, dict) or not isinstance(row.get("evidence_paths"), list):
            raise ValueError("Checker assessment row needs evidence paths")
        paths = []
        for path in row["evidence_paths"]:
            if not isinstance(path, str):
                raise ValueError("Checker evidence paths must be strings")
            if path.startswith("evidence:"):
                identifier = path.removeprefix("evidence:")
                if identifiers.get(identifier) != row.get("criterion_id"):
                    raise ValueError("Checker static observation does not match its criterion")
                referenced.add(identifier)
                path = str(Path(value["_contract_path"]).parent / "assessments" / repo / phase_id / ("evidence-" + identifier + ".json"))
            paths.append(path)
        row["evidence_paths"] = paths
    if referenced != set(identifiers):
        raise ValueError("Checker static observations and references differ")
    for key, expected in (("schema_version", 2), ("run_id", value["run_id"]), ("repo", repo), ("producer", "checker")):
        if key in assessment and assessment[key] != expected:
            raise ValueError("Checker assessment identity mismatch")
        assessment[key] = expected
    if delivery is not None:
        if "deliverable_binding" in assessment and assessment["deliverable_binding"] != delivery:
            raise ValueError("Checker deliverable binding differs from the selected snapshot")
        assessment["deliverable_binding"] = copy.deepcopy(delivery)
    assessment["agent_checker_phase_id"] = phase_id
    if amendments:
        for key, expected in (("checker_phase_id", phase_id),
                              ("fix_requirement_amendment_sha256s", [item["sha256"] for item in amendments])):
            if key in assessment and assessment[key] != expected:
                raise ValueError("Checker amendment binding differs from its phase")
            assessment[key] = expected
    return assessment


def static_entries(result):
    return result.get("static_evidence", []) if isinstance(result, dict) and "assessment" in result else []


def gaps(assessment, required_ids, allowed_ids=None):
    """Classify explicit requirement gaps without treating other rows as proven."""
    if assessment.get("requirements_match") is not True:
        raise ValueError("Checker did not confirm the approved requirements")
    rows = assessment.get("criteria")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("Checker assessment criteria must be objects")
    allowed = set(required_ids) if allowed_ids is None else set(allowed_ids)
    seen, missing = set(), []
    for row in rows:
        identifier = row.get("criterion_id")
        if not isinstance(identifier, str) or identifier not in allowed or identifier in seen:
            raise ValueError("Checker assessment has an unknown or duplicate criterion")
        seen.add(identifier)
        if (row.get("implementation") not in {"met", "partial", "unmet"}
                or row.get("verification") not in {"verified", "unverified", "failed"}
                or not isinstance(row.get("reason"), str) or not row["reason"].strip()
                or not isinstance(row.get("evidence_paths"), list)
                or any(not isinstance(path, str) or not path for path in row["evidence_paths"])):
            raise ValueError("Invalid checker assessment criterion")
        if row["implementation"] != "met" or row["verification"] != "verified" or not row["evidence_paths"]:
            missing.append(identifier)
    if not set(required_ids) <= seen:
        raise ValueError("Checker assessment does not cover all required criteria")
    return sorted(missing)


def evidence_record(entry, manifest_path, output_dir, value, *, delivery=None, dependencies=None):
    inspection = Path(output_dir) / ("inspection-" + entry["id"] + ".json")
    record = {"kind": "static", "producer": "checker", "status": "passed", "assertion": entry["assertion"],
              "environment": entry["environment"], "data_scope": entry["data_scope"],
              "claims": [{"id": entry["criterion_id"], "assertion": entry["assertion"]}],
              "before_manifest": manifest_path, "after_manifest": manifest_path, "artifact_paths": [str(inspection)]}
    matches = [item for item in value.get("_fix_amendments", [])
               if entry["criterion_id"] in {criterion["id"] for criterion in item["criteria"]}]
    if matches:
        if len(matches) != 1:
            raise ValueError("Static observation has ambiguous amendment")
        record.update(amendment_sha256=matches[0]["sha256"], checker_phase_id=Path(output_dir).name,
                      checker_inspection_path=str(inspection), checker_operation_bound=True)
    if dependencies:
        record["dependency_manifests"] = dict(dependencies)
        record["artifact_paths"].extend(dependencies.values())
    if delivery is not None:
        record["deliverable_binding"] = copy.deepcopy(delivery)
        record["artifact_paths"].append(delivery["path"])
    if value.get("workflow") == "fix" and entry["criterion_id"] in value["acceptance"]["criterion_ids"]:
        record["scenario"] = value["acceptance"]["original_scenario"]
    return record
