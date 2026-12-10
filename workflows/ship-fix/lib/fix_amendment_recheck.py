"""Identify a certified assessment made incomplete by later approved additions."""


def gap(value, repo, previous, registrations, *, workflow, verified_at, as_of=None):
    """Return only applicable mandatory additions absent from a sealed assessment."""
    workflow.require(value.get("workflow") == "fix" and previous.get("status") == "verified",
                     "Amendment recheck requires a verified fix state")
    assessment_path = workflow.absolute_file(previous.get("assessment_path"), value)
    digest = workflow.guarded_sha(assessment_path, value)
    workflow.require(previous.get("artifact_hashes", {}).get(str(assessment_path)) == digest,
                     "Previous fix assessment is not sealed")
    assessment = workflow.guarded_load(assessment_path, value)
    rows = assessment.get("criteria") if isinstance(assessment, dict) else None
    workflow.require(isinstance(rows, list), "Previous fix assessment lacks its criteria")
    ids = [row.get("criterion_id") for row in rows if isinstance(row, dict)]
    workflow.require(len(ids) == len(rows) and all(isinstance(item, str) for item in ids)
                     and len(set(ids)) == len(ids), "Invalid previous assessment criteria")
    additions, paths = {}, []
    for record in registrations:
        if as_of is not None and workflow.timestamp(record["at"]) > workflow.timestamp(as_of):
            continue
        if workflow.timestamp(record["at"]) <= workflow.timestamp(verified_at):
            continue
        current = [criterion for criterion in record["criteria"] if criterion.get("mandatory") is True
                   and repo in criterion.get("repos", []) and criterion.get("assessment_repo", repo) == repo
                   and criterion["id"] not in ids]
        if current:
            paths.extend([record["path"], record["state_path"]])
            additions.update((criterion["id"], record["sha256"]) for criterion in current)
    return {"assessment_path": str(assessment_path), "assessment_sha256": digest,
            "criterion_ids": sorted(additions), "amendment_sha256s": sorted(set(additions.values())),
            "paths": [str(assessment_path), *paths]}
