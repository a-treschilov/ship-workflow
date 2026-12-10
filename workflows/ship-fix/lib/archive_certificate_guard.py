"""Reject archive metadata writes that would invalidate verified evidence."""

from pathlib import Path


def intersects(left, right, *, workflow):
    """Treat ancestor and filesystem-alias relationships as conflicts."""
    return workflow.state.same_path_prefix(Path(left), Path(right), pinned=True)


def dependency_overlap(path, value, latest, *, workflow):
    evidence = [*latest.get("pre_review_evidence_paths", []), *latest.get("gate_evidence_paths", [])]
    assessment_path = latest.get("assessment_path")
    if assessment_path:
        report = workflow.guarded_load(workflow.absolute_file(assessment_path, value), value)
        evidence.extend(item for row in report.get("criteria", []) for item in row.get("evidence_paths", []))
    for evidence_path in evidence:
        record = workflow.guarded_load(workflow.absolute_file(evidence_path, value), value)
        workflow.require(isinstance(record, dict) and isinstance(record.get("dependency_manifests", {}), dict),
                         "Invalid archive evidence dependency bindings")
        for dependency, manifest_path in record.get("dependency_manifests", {}).items():
            workflow.require(dependency in value["repos"], "Unknown archive evidence dependency")
            manifest = workflow.manifest(value, dependency, manifest_path)
            root = Path(value["repo_paths"][dependency])
            if any(intersects(path, root / name, workflow=workflow) for name in manifest["files"]):
                return True
    return False


def eligible(path, contract, value, *, workflow):
    """Check source scopes, declared check inputs, deliverables and STORE roots."""
    path, contract = Path(path), Path(contract)
    workflow.require(path.is_absolute() and ".." not in path.parts, "Archive write path must be absolute")
    workflow.guard_path(path, value)
    guarded = workflow.state.guard_excluded_paths(path, workflow.read_policy(value), pinned=bool(workflow.read_policy(value)))
    if guarded != path:
        return False
    checks = []
    for group in ("preflight_checks", "pre_review_checks", "required_gates"):
        for entries in value.get(group, {}).values():
            checks.extend(entries)
    checks.extend(value.get("criteria", []))
    checks.extend(value.get("prerequisites", []))
    for check in checks:
        for item in check.get("input_paths", []):
            if intersects(path, item, workflow=workflow):
                return False
    for entries in value.get("deliverables", {}).values():
        for entry in entries:
            if intersects(path, entry["path"], workflow=workflow):
                return False
    for store in value.get("external_stores", {}).values():
        if intersects(path, store["path"], workflow=workflow):
            return False
    histories = {}
    for repo in value["repos"]:
        events = workflow.history(contract.parent / repo, value)
        workflow.require(events and events[-1][2].get("status") == "verified", "Archive requires verified repository history")
        histories[repo] = events[-1][2]
        if dependency_overlap(path, value, histories[repo], workflow=workflow):
            return False
    for repo in value["repos"]:
        root = Path(value["repo_paths"][repo])
        if not intersects(path, root, workflow=workflow):
            continue
        if len(path.parts) <= len(root.parts):
            return False
        if value.get("slice_schedules", {}).get(repo):
            return False
        latest = histories[repo]
        relative = "/".join(path.parts[len(root.parts):])
        names = workflow.source_names(value, repo)
        if workflow.in_scope(relative, [*latest.get("scope", []), *latest.get("source_scope", [])], names):
            return False
    return True
