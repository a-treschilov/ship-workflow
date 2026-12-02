"""Validate implementation matrices and their evidence."""

def matrix(value, repo, path, final, *, absolute_file, bound, criteria_for, guarded_load, proof, require, spec, state):
    record = guarded_load(absolute_file(path, value), value)
    bound(value, repo, record)
    entries = record.get("criteria")
    require(isinstance(entries, list), "Missing completion matrix")
    ids = [e.get("criterion_id") for e in entries]
    require(len(set(ids)) == len(ids), "Duplicate matrix criteria")
    required = {c["id"] for c in criteria_for(value, repo)}
    require(required <= set(ids), "Incomplete implementation matrix")
    sealed = [path]
    for entry in entries:
        spec(value, repo, entry["criterion_id"])
        require(entry.get("status") in {"verified", "unverified"}, "Invalid matrix status")
        for field in ("implementation", "assertion", "reason"):
            state.text(entry.get(field), "matrix " + field)
        require(isinstance(entry.get("evidence_paths"), list), "Missing matrix evidence list")
        if entry["status"] == "verified":
            require(entry["evidence_paths"], "Verified matrix row lacks proof")
        sealed += row_evidence(value, repo, entry, final, absolute_file=absolute_file,
                               guarded_load=guarded_load, proof=proof, require=require)
    return sealed


def submission_evidence_errors(value, repo, path, final, key, *, absolute_file, bound, guarded_load, proof, require, spec):
    record = guarded_load(absolute_file(path, value), value)
    bound(value, repo, record)
    entries = record.get(key)
    require(isinstance(entries, list), "Missing matrix rows")
    errors = []
    for entry in entries:
        identifier = entry.get("criterion_id")
        try:
            spec(value, repo, identifier)
            paths = entry.get("evidence_paths")
            require(isinstance(paths, list), "Missing matrix evidence list")
            require(entry.get("status") != "verified" or paths, "Verified matrix row lacks proof")
        except (ValueError, TypeError, KeyError) as error:
            errors.append(f"{identifier}: {error}")
            continue
        for path in paths:
            try:
                status = guarded_load(absolute_file(path, value), value).get("status")
                if entry.get("status") == "verified":
                    status = "passed"
                require(status in {"passed", "failed", "unverified"}, "Invalid evidence status")
                proof(value, repo, path, final, identifier, expected_status=status)
            except (ValueError, TypeError, KeyError, OSError) as error:
                errors.append(f"{identifier} / {path}: {error}")
    return errors


def slice_matrix(value, repo, item, path, final, *, absolute_file, bound, guarded_load, proof, require, state):
    record = guarded_load(absolute_file(path, value), value)
    bound(value, repo, record)
    entries = record.get("rows")
    require(isinstance(entries, list), "Missing slice matrix rows")
    wanted = {(c["criterion_id"], c["part"]) for c in item["contributions"]}
    seen = {(e.get("criterion_id"), e.get("part")) for e in entries}
    require(len(seen) == len(entries) and wanted <= seen, "Slice matrix must cover every slice contribution once")
    sealed = [path]
    for entry in entries:
        require(entry.get("status") in {"verified", "unverified"}, "Invalid slice matrix status")
        for field in ("assertion", "reason"):
            state.text(entry.get(field), "slice matrix " + field)
        require(isinstance(entry.get("evidence_paths"), list), "Missing slice matrix evidence list")
        if entry["status"] == "verified":
            require(entry["evidence_paths"], "Verified slice row lacks proof")
        sealed += row_evidence(value, repo, entry, final, absolute_file=absolute_file,
                               guarded_load=guarded_load, proof=proof, require=require)
    return sealed


def row_evidence(value, repo, entry, final, *, absolute_file, guarded_load, proof, require):
    sealed = []
    for evidence_path in entry["evidence_paths"]:
        evidence_status = guarded_load(absolute_file(evidence_path, value), value).get("status")
        if entry["status"] == "verified":
            evidence_status = "passed"
        require(evidence_status in {"passed", "failed", "unverified"}, "Invalid evidence status")
        sealed += proof(value, repo, evidence_path, final, entry["criterion_id"], expected_status=evidence_status)
    return sealed
