"""Validate author-proposed matrix rows for newly approved fix criteria."""

import json


def prompt(context, *, legacy=False):
    """Describe exactly the source and approved omissions the author must map."""
    required = {"contract_path", "repo", "repo_path", "state_path", "state_sha256", "source_manifest",
                "matrix_path", "matrix_sha256", "amendment_sha256s", "missing_criteria", "read_excludes"}
    if not isinstance(context, dict) or set(context) != required:
        raise ValueError("Invalid matrix refresh context")
    instructions = ("If the mapping cannot be made without missing information, return {status:\"blocked\",reason:\"...\"}.\n"
                    if legacy else
                    "If the requirement is not implemented, say so in implementation and reason and describe the "
                    "expected assertion; do not invent source locations. If essential information is missing, return "
                    "{status:\"blocked\",reason:\"...\"}.\n")
    return ("RESULT_MODE=return\nInspect the bound source and map each missing approved requirement to its "
            "implementation and assertion. Do not edit files or claim verification. Return exactly JSON "
            "{rows:[{criterion_id,implementation,assertion,reason}]}; include every missing criterion once. "
            + instructions +
            "Inputs (JSON):\n" + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n")


def accepted_prompts(context):
    """Preserve audit and re-entry for dispatches written before the prompt change."""
    return (prompt(context), prompt(context, legacy=True))


def missing(value, repo, base):
    """Find missing approved additions without masking an incomplete original matrix."""
    if not isinstance(base, dict) or not isinstance(base.get("criteria"), list):
        raise ValueError("Invalid base matrix")
    entries = base["criteria"]
    ids = [entry.get("criterion_id") for entry in entries if isinstance(entry, dict)]
    if (len(ids) != len(entries) or any(not isinstance(identifier, str) for identifier in ids)
            or len(ids) != len(set(ids))):
        raise ValueError("Invalid base matrix rows")
    required = {criterion["id"] for criterion in value["criteria"]
                if criterion.get("mandatory") is True and repo in criterion.get("repos", [])
                and criterion.get("assessment_repo", repo) == repo}
    additions = {criterion["id"] for record in value.get("_fix_amendments", [])
                 for criterion in record["criteria"] if criterion.get("mandatory") is True
                 and repo in criterion.get("repos", []) and criterion.get("assessment_repo", repo) == repo}
    omitted = required - set(ids)
    if not omitted <= additions:
        raise ValueError("Base matrix omits an original requirement")
    return sorted(omitted)


def decode(text, expected_ids):
    """Accept one explicitly unverified mapping for each missing criterion."""
    try:
        result = json.loads(text)
    except (TypeError, ValueError) as error:
        raise ValueError("Matrix refresh must return JSON") from error
    if not isinstance(result, dict) or set(result) != {"rows"} or not isinstance(result["rows"], list):
        raise ValueError("Matrix refresh must return rows")
    rows = {}
    for row in result["rows"]:
        if (not isinstance(row, dict)
                or set(row) != {"criterion_id", "implementation", "assertion", "reason"}
                or not isinstance(row.get("criterion_id"), str)
                or row["criterion_id"] not in expected_ids or row["criterion_id"] in rows
                or any(not isinstance(row.get(key), str) or not row[key].strip()
                       for key in ("implementation", "assertion", "reason"))):
            raise ValueError("Invalid matrix refresh row")
        rows[row["criterion_id"]] = {**row, "status": "unverified", "evidence_paths": []}
    if set(rows) != set(expected_ids):
        raise ValueError("Matrix refresh does not cover the missing criteria")
    return [rows[identifier] for identifier in sorted(rows)]


def extend(base, rows):
    """Preserve the sealed base rows and append only distinct new mappings."""
    if not isinstance(base, dict) or not isinstance(base.get("criteria"), list):
        raise ValueError("Invalid base matrix")
    old = base["criteria"]
    identifiers = [row.get("criterion_id") for row in old if isinstance(row, dict)]
    if (len(identifiers) != len(old) or any(not isinstance(identifier, str) for identifier in identifiers)
            or len(set(identifiers)) != len(identifiers)):
        raise ValueError("Invalid base matrix rows")
    incoming = [row["criterion_id"] for row in rows]
    if len(set(incoming)) != len(incoming) or set(incoming) & set(identifiers):
        raise ValueError("Matrix refresh cannot replace an existing row")
    return {**base, "criteria": [*old, *rows]}
